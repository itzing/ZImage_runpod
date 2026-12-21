import ast
import base64
import copy
import hashlib
import io
import json
import logging
import math
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from krea2_i2i import configure_i2i
from krea2_inpaint import prepare_inpaint, configure_inpaint, composite_inpaint
from krea2_regional_workflow import configure_regional, prepare_regions


def png_bytes(image):
    output = io.BytesIO()
    image.save(output, format='PNG')
    return output.getvalue()


class InpaintTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.source = self.folder / 'source.png'
        self.source.write_bytes(png_bytes(Image.new('RGB', (512, 512), (20, 40, 60))))
        self.mask_bytes = png_bytes(Image.new('L', (512, 512), 128))
        self.binding = {'job_id': 'job', 'model_id': 'krea2-turbo', 'attempt_id': 'attempt', 'direction': 'engui_to_endpoint'}
        self.request = {
            '__secure_binding': self.binding,
            '__inpaint_authenticated': True,
            'inpaint': {'mask_role': 'edit_mask', 'mask_sha256': hashlib.sha256(self.mask_bytes).hexdigest()},
            'media_inputs': [{'role': role, 'envelope': {'binding': {**self.binding, 'role': role, 'kind': 'image'}}} for role in ['init_image', 'edit_mask']],
        }

    def decrypt(self, descriptor, target):
        Path(target).write_bytes(self.source.read_bytes() if descriptor['role'] == 'init_image' else self.mask_bytes)
        return target

    def prepare(self):
        return prepare_inpaint(self.request, self.folder, self.source, 512, 512, self.decrypt)

    def test_prepare_validates_source_and_mask(self):
        result = self.prepare()
        self.assertEqual(Path(result).read_bytes(), self.mask_bytes)

    def test_rejects_plaintext_missing_duplicate_and_unbound_media(self):
        original = copy.deepcopy(self.request)
        for role_index in range(2):
            for key in ['job_id', 'attempt_id', 'model_id', 'role', 'kind', 'direction']:
                self.request = copy.deepcopy(original)
                self.request['media_inputs'][role_index]['envelope']['binding'][key] = 'wrong'
                with self.assertRaises(ValueError):
                    self.prepare()
        for changed in [
            {'__inpaint_authenticated': False}, {'__secure_binding': {}},
            {'media_inputs': original['media_inputs'][:1]},
            {'media_inputs': original['media_inputs'] * 2},
            {'inpaint': {'mask_role': 'edit_mask', 'mask_sha256': '0' * 64}},
            {'inpaint': {'mask_role': 'region_mask_0', 'mask_sha256': original['inpaint']['mask_sha256']}},
        ]:
            self.request = {**copy.deepcopy(original), **changed}
            with self.assertRaises(ValueError):
                self.prepare()

    def test_rejects_invalid_masks(self):
        for image in [Image.new('L', (256, 512), 255), Image.new('L', (512, 512), 0),
                      Image.new('RGB', (512, 512), 'red'), Image.new('RGBA', (512, 512), (255, 255, 255, 0))]:
            self.mask_bytes = png_bytes(image)
            self.request['inpaint']['mask_sha256'] = hashlib.sha256(self.mask_bytes).hexdigest()
            with self.assertRaises(ValueError):
                self.prepare()

    def test_rejects_source_resize_orientation_and_invalid_dimensions(self):
        self.source.write_bytes(png_bytes(Image.new('RGB', (576, 512))))
        with self.assertRaises(ValueError):
            self.prepare()
        image = Image.new('RGB', (512, 512))
        exif = Image.Exif()
        exif[274] = 6
        image.save(self.source, exif=exif)
        with self.assertRaises(ValueError):
            self.prepare()
        for width, height in [(True, 512), (513, 512), (256, 512), (2048, 2048)]:
            with self.assertRaises(ValueError):
                prepare_inpaint(self.request, self.folder, self.source, width, height, self.decrypt)

    def test_graph_composes_source_denoise_and_regional_routing_without_mutation(self):
        regions = [{'prompt': 'cube', 'loras': [['cube.safetensors', .8]], 'mask_path': '/synthetic/region.png'}]
        for denoise in [0, .35, 1]:
            original = configure_i2i(json.loads((ROOT / 'workflow/krea2_i2i.json').read_text()), image_path=str(self.source),
                                     prompt='synthetic scene', seed=42, steps=8, cfg=1, width=512, height=512, denoise=denoise)
            before = copy.deepcopy(original)
            graph = configure_regional(configure_inpaint(original, '/synthetic/edit.png'), regions)
            self.assertEqual(original, before)
            self.assertEqual(graph['3']['inputs']['denoise'], denoise)
            self.assertEqual(graph['3']['inputs']['latent_image'], ['inpaint_latent', 0])
            self.assertEqual(graph['inpaint_latent']['inputs']['samples'], ['62', 0])
            self.assertEqual(graph['3']['inputs']['model'], ['regional_apply', 0])
            self.assertEqual(graph['inpaint_mask']['inputs']['image'], '/synthetic/edit.png')
            self.assertEqual(graph['regional_0_mask']['inputs']['image'], '/synthetic/region.png')
        with self.assertRaises(ValueError):
            configure_inpaint(json.loads((ROOT / 'workflow/krea2.json').read_text()), '/synthetic/edit.png')

    def test_original_pixels_preserved_with_black_mask_and_gray_blending(self):
        original = Image.new('RGBA', (4, 1))
        original.putdata([(20, 40, 60, 127), (40, 80, 120, 255), (60, 100, 140, 255), (80, 120, 160, 255)])
        original.save(self.source)
        mask = Image.new('L', (4, 1))
        mask.putdata([0, 0, 128, 255])
        mask_path = self.folder / 'mask.png'
        mask.save(mask_path)
        generated = Image.new('RGB', (4, 1), (200, 200, 200))
        result = Image.open(io.BytesIO(composite_inpaint(png_bytes(generated), self.source, mask_path)))
        self.assertEqual(result.format, 'PNG')
        self.assertEqual(result.getpixel((0, 0)), original.getpixel((0, 0)))
        self.assertEqual(result.getpixel((1, 0)), original.getpixel((1, 0)))
        self.assertEqual(result.getpixel((3, 0)), (200, 200, 200, 255))
        self.assertTrue(60 < result.getpixel((2, 0))[0] < 200)
        with self.assertRaises(ValueError):
            composite_inpaint(png_bytes(Image.new('RGB', (8, 8))), self.source, mask_path)

    def test_actual_handler_composes_masks_and_returns_composited_encrypted_result(self):
        tree = ast.parse((ROOT / 'handler.py').read_text())
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in
                     {'handler', 'decrypt_secure_input', 'get_secure_media_input', 'apply_dynamic_loras_to_krea2_workflow', 'apply_dynamic_loras_to_model_chain'}]
        output = png_bytes(Image.new('RGB', (512, 512), (200, 200, 200)))
        mask = Image.new('L', (512, 512), 0)
        mask.paste(255, (256, 0, 512, 512))
        self.mask_bytes = png_bytes(mask)
        self.request['inpaint']['mask_sha256'] = hashlib.sha256(self.mask_bytes).hexdigest()
        source_descriptor = self.request['media_inputs'][0]
        region_descriptor = {'role': 'region_mask_0', 'envelope': {'binding': {**self.binding, 'role': 'region_mask_0', 'kind': 'image'}}}
        regional = {'regions': [{'prompt': 'synthetic cube', 'loras': [['cube.safetensors', .8]],
                                 'mask_role': 'region_mask_0', 'mask_sha256': hashlib.sha256(self.mask_bytes).hexdigest()}]}
        captured_graphs = []
        captured_outputs = []

        def outputs(socket, graph):
            captured_graphs.append(graph)
            return {'9': [base64.b64encode(output).decode()]}, [], 'synthetic-prompt-id'

        def encrypt_result(data, *arguments):
            captured_outputs.append(data)
            return {'status': 'synthetic-encrypted'}

        namespace = {
            'os': os, 'uuid': uuid, 'json': json, 'math': math, 'base64': base64,
            'logger': logging.getLogger('test'), 'server_address': '127.0.0.1', 'client_id': 'fixture',
            'comfy_input_directory': lambda task: str(self.folder), 'collect_db_snapshot': lambda: {},
            'collect_cleanup_state': lambda: {'history_count': 0, 'files': {}}, 'diff_db_snapshot': lambda *args: {},
            'cleanup_runtime_artifacts': lambda *args: None, 'mask_job_input_for_log': lambda request: '[REDACTED]',
            'decrypt_structured_envelope': lambda secure: secure['fixture_payload'],
            'get_transport_request': lambda request: {'output_dir': str(self.folder), 'output_file_name': 'result.bin'},
            'decrypt_media_input_to_file': self.decrypt, 'is_mock_secure_flow_enabled': lambda: False,
            'normalize_lora_entries': lambda request: request.get('lora', []), 'stage_lora_entries': lambda entries: entries,
            'load_workflow': lambda filename: json.loads((ROOT / filename).read_text()),
            'to_nearest_multiple_of_16': lambda size: size, 'configure_i2i': configure_i2i,
            'prepare_inpaint': prepare_inpaint, 'configure_inpaint': configure_inpaint, 'composite_inpaint': composite_inpaint,
            'prepare_regions': prepare_regions, 'configure_regional': configure_regional,
            'websocket': Mock(), 'get_outputs': outputs, 'encrypt_result_to_transport': encrypt_result,
            'normalize_transport_failure': lambda *args: {'failed': True},
        }
        exec(compile(ast.Module(body=functions, type_ignores=[]), 'handler.py', 'exec'), namespace)
        for with_mask in [True, False]:
            payload = {'prompt': 'synthetic scene', 'regional': regional}
            if with_mask:
                payload['inpaint'] = self.request['inpaint']
            request = {'mode': 'i2i', 'task_type': 'image_to_image', 'width': 512, 'height': 512, 'denoise': .65,
                       '_secure': {'wrapped_key': 'fixture', 'binding': self.binding, 'fixture_payload': payload},
                       'media_inputs': [source_descriptor, *([self.request['media_inputs'][1]] if with_mask else []), region_descriptor]}
            with patch('urllib.request.urlopen', return_value=Mock()):
                result = namespace['handler']({'id': 'fixture', 'input': request})
            self.assertEqual(result, {'transport_result': {'status': 'synthetic-encrypted'}})
            graph = captured_graphs[-1]
            self.assertEqual(graph['3']['inputs']['model'], ['regional_apply', 0])
            self.assertEqual(graph['3']['inputs']['denoise'], .65)
            self.assertEqual(graph['3']['inputs']['latent_image'], ['inpaint_latent', 0] if with_mask else ['62', 0])
        result_image = Image.open(io.BytesIO(captured_outputs[0]))
        self.assertEqual(result_image.getpixel((0, 0)), (20, 40, 60))
        self.assertEqual(result_image.getpixel((511, 0)), (200, 200, 200))
        self.assertEqual(captured_outputs[1], output)
        for marker in [False, True]:
            request = {'mode': 'inpaint', 'width': 512, 'height': 512, '__inpaint_authenticated': marker,
                       'media_inputs': self.request['media_inputs'], 'inpaint': self.request['inpaint']}
            with self.assertRaises(ValueError):
                namespace['handler']({'id': 'fixture', 'input': request})


if __name__ == '__main__':
    unittest.main()
