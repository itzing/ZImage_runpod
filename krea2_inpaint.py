import copy
import hashlib
import io
from pathlib import Path

from PIL import Image


def bound_media_input(job_input, role):
    binding = job_input.get('__secure_binding')
    if not isinstance(binding, dict) or binding.get('model_id') != 'krea2-turbo':
        raise ValueError('Inpainting requires a Krea2 encrypted request')
    matches = [descriptor for descriptor in job_input.get('media_inputs', []) if descriptor.get('role') == role]
    if len(matches) != 1:
        raise ValueError('Inpainting requires one encrypted source and one edit mask')
    descriptor = matches[0]
    media_binding = descriptor.get('envelope', {}).get('binding', {})
    if any(not binding.get(key) or media_binding.get(key) != binding[key] for key in ('job_id', 'model_id', 'attempt_id')):
        raise ValueError('Inpainting input belongs to a different generation')
    if media_binding.get('direction') != 'engui_to_endpoint' or media_binding.get('role') != role or media_binding.get('kind') != 'image':
        raise ValueError('Invalid inpainting media binding')
    return descriptor


def prepare_inpaint(job_input, task_dir, source_path, width, height, decrypt_media):
    if not job_input.get('__inpaint_authenticated'):
        raise ValueError('Inpainting requires authenticated encrypted settings')
    settings = job_input.get('inpaint')
    if not isinstance(settings, dict) or set(settings) != {'mask_role', 'mask_sha256'} or settings['mask_role'] != 'edit_mask':
        raise ValueError('Invalid inpainting settings')
    expected_hash = settings['mask_sha256']
    if not isinstance(expected_hash, str) or len(expected_hash) != 64 or any(character not in '0123456789abcdef' for character in expected_hash):
        raise ValueError('Invalid edit mask hash')
    if any(isinstance(size, bool) or not isinstance(size, int) or not 512 <= size <= 2048 or size % 64 for size in (width, height)) or width * height > 2097152:
        raise ValueError('Inpainting dimensions must be 512..2048, multiples of 64, at most 2MP')
    bound_media_input(job_input, 'init_image')
    descriptor = bound_media_input(job_input, 'edit_mask')
    with Image.open(source_path) as source:
        if source.size != (width, height) or source.getexif().get(274, 1) != 1 or getattr(source, 'n_frames', 1) != 1:
            raise ValueError('Inpainting source must match output dimensions and have normalized orientation')
    mask_path = Path(task_dir) / 'edit_mask.png'
    decrypt_media(descriptor, str(mask_path))
    if hashlib.sha256(mask_path.read_bytes()).hexdigest() != expected_hash:
        raise ValueError('Edit mask hash mismatch')
    with Image.open(mask_path) as mask:
        if mask.size != (width, height) or mask.getexif().get(274, 1) != 1 or getattr(mask, 'n_frames', 1) != 1:
            raise ValueError('Edit mask must match source dimensions and have normalized orientation')
        red, green, blue, alpha = mask.convert('RGBA').split()
        if alpha.getextrema() != (255, 255) or red.tobytes() != green.tobytes() or red.tobytes() != blue.tobytes():
            raise ValueError('Edit mask must be opaque grayscale')
        if red.getextrema()[1] == 0:
            raise ValueError('Edit mask contains no editable pixels')
    return str(mask_path)


def configure_inpaint(graph, mask_path):
    if not mask_path or graph.get('62', {}).get('class_type') != 'VAEEncode':
        raise ValueError('Inpainting requires an encoded source and edit mask')
    configured = copy.deepcopy(graph)
    sampler = configured['3']['inputs']
    configured['inpaint_mask'] = {'class_type': 'LoadImageMask', 'inputs': {'image': mask_path, 'channel': 'red'}}
    configured['inpaint_latent'] = {'class_type': 'SetLatentNoiseMask', 'inputs': {'samples': list(sampler['latent_image']), 'mask': ['inpaint_mask', 0]}}
    sampler['latent_image'] = ['inpaint_latent', 0]
    return configured


def composite_inpaint(image_bytes, source_path, mask_path):
    with Image.open(source_path) as original, Image.open(mask_path) as edit_mask, Image.open(io.BytesIO(image_bytes)) as generated:
        if original.size != edit_mask.size or generated.size != original.size:
            raise ValueError('Inpainting result dimensions do not match the source')
        mode = 'RGBA' if 'A' in original.getbands() or 'transparency' in original.info else 'RGB'
        result = Image.composite(generated.convert(mode), original.convert(mode), edit_mask.convert('L'))
        output = io.BytesIO()
        result.save(output, format='PNG')
        return output.getvalue()
