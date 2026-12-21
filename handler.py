import math
from krea2_i2i import configure_i2i, comfy_input_directory
from krea2_identity_edit import build_identity_edit
from krea2_regional_workflow import prepare_regions, configure_regional
from krea2_inpaint import prepare_inpaint, configure_inpaint, composite_inpaint
import runpod
from runpod.serverless.utils import rp_upload
import os
import re
import websocket
import base64
import json
import uuid
import logging
import urllib.request
import urllib.parse
import binascii # Base64 에러 처리를 위해 import
import subprocess
import time
import shutil
import hashlib
import boto3
from botocore.exceptions import NoCredentialsError
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# 로깅 설정
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


server_address = os.getenv('SERVER_ADDRESS', '127.0.0.1')
client_id = str(uuid.uuid4())

WRAPPED_KEY_PREFIX = 'v1:'
MOCK_RESULT_IMAGE_BASE64 = 'iVBORw0KGgoAAAANSUhEUgAAAIAAAACACAIAAABMXPacAAAA/ElEQVR42u3RgQkAMBACMUf/zW3XEAIOcJI0nd54/v4DAPIBeCAfgAfyAXggH4AH8gF4IB+AB/IBeCAfgAfyAXggH4AH8gF4IB+AB/IBeCAfgAfyAXggH4AHAOR7AEC+BwDkewBAvgcA5HsAQL4HAOR7AEC+BwDkewBAvgcA5HsAQL4HAOR7AEC+BwDk21+u2wMAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAACuD9FLlvr9zn4JAAAAAElFTkSuQmCC'
LORA_CACHE_RELATIVE_DIR = os.getenv('LORA_CACHE_RELATIVE_DIR', '_runtime_cache').strip('/ ')
LORA_CACHE_ROOT = os.path.abspath(os.getenv('LORA_CACHE_DIR', f'/ComfyUI/models/loras/{LORA_CACHE_RELATIVE_DIR}'))
LORA_SOURCE_ROOTS = [
    root
    for root in (
        os.getenv('LORA_SOURCE_ROOTS', '/runpod-volume/loras:/ComfyUI/models/loras')
        .split(os.pathsep)
    )
    if root
]


def mask_job_input_for_log(job_input):
    masked = dict(job_input)

    if 'prompt' in masked:
        masked['prompt'] = '[REDACTED]'
    if 'negative_prompt' in masked:
        masked['negative_prompt'] = '[REDACTED]'
    if 'negativePrompt' in masked:
        masked['negativePrompt'] = '[REDACTED]'

    if '_secure' in masked:
        masked['_secure'] = {
            'v': masked.get('_secure', {}).get('v'),
            'alg': masked.get('_secure', {}).get('alg'),
            'kid': masked.get('_secure', {}).get('kid'),
            'ts': masked.get('_secure', {}).get('ts'),
            'nonce': '[REDACTED]',
            'ciphertext': '[REDACTED]'
        }

    if 'regional' in masked:
        masked['regional'] = '[REDACTED]'
    if 'inpaint' in masked:
        masked['inpaint'] = '[REDACTED]'

    if 'lora' in masked:
        masked['lora'] = '[REDACTED]'

    return masked


def decode_encryption_key():
    key_b64 = os.getenv('ZIMAGE_FIELD_ENC_KEY_B64') or os.getenv('FIELD_ENC_KEY_B64')
    if not key_b64:
        return None

    try:
        key = base64.b64decode(key_b64)
    except Exception as error:
        raise Exception(f"Invalid encryption key encoding: {error}")

    if len(key) != 32:
        raise Exception(f"Invalid encryption key length: expected 32 bytes, got {len(key)}")

    return key


def serialize_binding(binding):
    return json.dumps(binding, separators=(',', ':'), sort_keys=True).encode('utf-8')


def unwrap_dek(master_key, wrapped_key):
    if not isinstance(wrapped_key, str) or not wrapped_key.startswith(WRAPPED_KEY_PREFIX):
        raise Exception('Wrapped key prefix is invalid')

    try:
        payload = base64.b64decode(wrapped_key[len(WRAPPED_KEY_PREFIX):])
    except Exception as error:
        raise Exception(f'Wrapped key must be valid base64: {error}')

    if len(payload) <= 28:
        raise Exception('Wrapped key payload is too short')

    nonce = payload[:12]
    ciphertext = payload[12:-16]
    tag = payload[-16:]

    try:
        return AESGCM(master_key).decrypt(nonce, ciphertext + tag, b'engui:wrapped-key:v1')
    except Exception as error:
        raise Exception(f'Failed to unwrap DEK: {error}')


def decrypt_structured_envelope(envelope):
    key = decode_encryption_key()
    if not key:
        raise Exception('Secure payload received but FIELD_ENC_KEY_B64 is missing')

    binding = envelope.get('binding')
    wrapped_key = envelope.get('wrapped_key')
    nonce_b64 = envelope.get('nonce')
    ciphertext_b64 = envelope.get('ciphertext')

    if not binding or not wrapped_key or not nonce_b64 or not ciphertext_b64:
        raise Exception('Structured secure payload is missing required fields')

    dek = unwrap_dek(key, wrapped_key)

    try:
        nonce = base64.b64decode(nonce_b64)
        ciphertext = base64.b64decode(ciphertext_b64)
    except Exception as error:
        raise Exception(f'Failed to decode structured secure payload: {error}')

    try:
        plaintext = AESGCM(dek).decrypt(nonce, ciphertext, serialize_binding(binding))
        return json.loads(plaintext.decode('utf-8'))
    except Exception as error:
        raise Exception(f'Failed to decrypt structured secure payload: {error}')


def encrypt_result_to_transport(plaintext_bytes, job_id, model_id, attempt_id, output_path, kind='image', mime='image/png'):
    master_key = decode_encryption_key()
    if not master_key:
        raise Exception('FIELD_ENC_KEY_B64 is required to encrypt transport result')

    dek = os.urandom(32)
    binding = {
        'job_id': job_id,
        'model_id': model_id,
        'attempt_id': attempt_id,
        'direction': 'endpoint_to_engui',
        'role': 'result',
        'kind': kind,
    }

    nonce = os.urandom(12)
    ciphertext_with_tag = AESGCM(dek).encrypt(nonce, plaintext_bytes, serialize_binding(binding))

    wrap_nonce = os.urandom(12)
    wrapped_key_payload = AESGCM(master_key).encrypt(wrap_nonce, dek, b'engui:wrapped-key:v1')
    wrapped_key = WRAPPED_KEY_PREFIX + base64.b64encode(wrap_nonce + wrapped_key_payload).decode('utf-8')

    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    with open(output_path, 'wb') as output_file:
        output_file.write(ciphertext_with_tag)

    return {
        'status': 'completed',
        'result_media': {
            'kind': kind,
            'mime': mime,
            'storage_path': output_path,
            'envelope': {
                'v': 1,
                'wrapped_key': wrapped_key,
                'nonce': base64.b64encode(nonce).decode('utf-8'),
                'binding': binding,
            },
        },
    }


def normalize_transport_failure(code, message):
    return {
        'status': 'failed',
        'error': {
            'code': code,
            'message': message,
        },
    }


def get_transport_request(job_input):
    transport_request = job_input.get('transport_request') or {}
    output_dir = transport_request.get('output_dir')
    if not output_dir or not isinstance(output_dir, str):
        return None
    output_dir = output_dir.rstrip('/')
    if not output_dir.startswith('/runpod-volume/'):
        raise Exception('transport_request.output_dir must be under /runpod-volume/')
    output_file_name = transport_request.get('output_file_name')
    if output_file_name is not None and (not isinstance(output_file_name, str) or not output_file_name.strip()):
        raise Exception('transport_request.output_file_name must be a non-empty string when provided')
    return {
        'output_dir': output_dir,
        'output_file_name': output_file_name.strip() if isinstance(output_file_name, str) else None,
    }


def decrypt_media_input_to_file(descriptor, output_file_path):
    key = decode_encryption_key()
    if not key:
        raise Exception('Secure media input received but FIELD_ENC_KEY_B64 is missing')

    storage_path = descriptor.get('storage_path')
    envelope = descriptor.get('envelope') or {}
    binding = envelope.get('binding')
    wrapped_key = envelope.get('wrapped_key')
    nonce_b64 = envelope.get('nonce')

    if not storage_path or not binding or not wrapped_key or not nonce_b64:
        raise Exception('Secure media input descriptor is incomplete')

    with open(storage_path, 'rb') as input_file:
        ciphertext_with_tag = input_file.read()

    dek = unwrap_dek(key, wrapped_key)
    try:
        nonce = base64.b64decode(nonce_b64)
    except Exception as error:
        raise Exception(f'Failed to decode secure media nonce: {error}')

    try:
        plaintext = AESGCM(dek).decrypt(nonce, ciphertext_with_tag, serialize_binding(binding))
    except Exception as error:
        raise Exception(f'Failed to decrypt secure media input: {error}')

    os.makedirs(os.path.dirname(output_file_path), exist_ok=True)
    with open(output_file_path, 'wb') as output_file:
        output_file.write(plaintext)

    return output_file_path


def get_secure_media_input(job_input, roles):
    media_inputs = job_input.get('media_inputs') or []
    for descriptor in media_inputs:
        if descriptor.get('role') in roles:
            return descriptor
    return None


def is_mock_secure_flow_enabled():
    value = (os.getenv('ZIMAGE_MOCK_SECURE_FLOW') or '').strip().lower()
    return value in ('1', 'true', 'yes', 'on')


def get_mock_failure_mode():
    return (os.getenv('ZIMAGE_MOCK_FAILURE') or '').strip().lower()


def build_secure_result_filename(job_id, attempt_id, extension='bin'):
    safe_job_id = re.sub(r'[^a-zA-Z0-9._-]', '_', str(job_id or 'unknown-job'))
    safe_attempt_id = re.sub(r'[^a-zA-Z0-9._-]', '_', str(attempt_id or 'unknown-attempt'))
    safe_extension = re.sub(r'[^a-zA-Z0-9]', '', str(extension or 'bin')) or 'bin'
    return f'{safe_job_id}__{safe_attempt_id}__result.{safe_extension}'



def build_mock_secure_response(job, job_input, transport_request, task_id):
    failure_mode = get_mock_failure_mode()
    if failure_mode in ('transport', 'result'):
        return {
            'transport_result': normalize_transport_failure(
                'MOCK_TRANSPORT_FAILURE',
                'Mock secure flow forced a transport failure'
            )
        }

    if not transport_request:
        raise Exception('Mock secure flow requires transport_request.output_dir')

    secure_binding = job_input.get('__secure_binding', {}) or {}
    lora_list = job_input.get('lora', []) if isinstance(job_input.get('lora'), list) else []
    has_lora = len(lora_list) > 0
    workflow_mode = 'lora' if has_lora else 'text-only'
    first_lora_path = None
    first_lora_weight = None
    if has_lora:
        first_lora = lora_list[0]
        if isinstance(first_lora, list) and len(first_lora) >= 1:
            first_lora_path = first_lora[0]
        if isinstance(first_lora, list) and len(first_lora) >= 2:
            first_lora_weight = first_lora[1]

    job_id = secure_binding.get('job_id') or job_input.get('job_id') or job_input.get('jobId')
    if not job_id:
        if isinstance(job.get('id'), str) and job.get('id'):
            job_id = job.get('id')
        elif isinstance(job.get('id'), dict):
            job_id = job.get('id').get('id') or job.get('id').get('jobId')
    if not job_id:
        job_id = 'unknown-job'

    attempt_id = secure_binding.get('attempt_id') or job_input.get('attempt_id') or 'unknown-attempt'
    model_id = secure_binding.get('model_id') or job_input.get('model_id') or 'z-image'
    output_file_name = transport_request.get('output_file_name') or build_secure_result_filename(job_id, attempt_id)
    output_path = os.path.join(transport_request['output_dir'], output_file_name)

    image_bytes = base64.b64decode(MOCK_RESULT_IMAGE_BASE64)
    transport_result = encrypt_result_to_transport(
        image_bytes,
        job_id,
        model_id,
        attempt_id,
        output_path,
        'image',
        'image/png'
    )

    response_payload = {
        'transport_result': transport_result,
        'mock': {
            'enabled': True,
            'task_id': task_id,
            'mode': 'secure-transport-success',
            'workflow_mode': workflow_mode,
            'lora_count': len(lora_list),
            'first_lora_path': first_lora_path,
            'first_lora_weight': first_lora_weight,
        }
    }

    if job_input.get('return_url', False):
        file_name = f'{task_id}-mock.png'
        image_url = upload_to_r2(MOCK_RESULT_IMAGE_BASE64, file_name)
        if image_url:
            response_payload['image_url'] = image_url

    return response_payload


def encrypt_output_bytes(plaintext_bytes, mime, aad=b'engui:zimage:result:v1'):
    """Encrypt response payload bytes using FIELD_ENC_KEY_B64."""
    key = decode_encryption_key()
    if not key:
        raise Exception("FIELD_ENC_KEY_B64 is required to encrypt output")

    nonce = os.urandom(12)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext_bytes, aad)

    return {
        'v': 1,
        'alg': 'AES-256-GCM',
        'kid': os.getenv('ZIMAGE_FIELD_ENC_KID', 'zimage-k1'),
        'nonce': base64.b64encode(nonce).decode('utf-8'),
        'ciphertext': base64.b64encode(ciphertext).decode('utf-8'),
        'mime': mime,
    }


def encrypt_output_image(image_data_base64):
    """Encrypt image bytes for response payload using FIELD_ENC_KEY_B64."""
    try:
        image_bytes = base64.b64decode(image_data_base64)
    except Exception as error:
        raise Exception(f"Failed to decode image bytes for encryption: {error}")

    return encrypt_output_bytes(image_bytes, 'image/png')


def encrypt_pose_keypoint_artifact(pose_keypoint_artifact):
    if not pose_keypoint_artifact:
        return None
    payload = json.dumps(pose_keypoint_artifact.get('json'), separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    encrypted = encrypt_output_bytes(payload, 'application/json', b'engui:zimage:pose-keypoint:v1')
    encrypted['filename'] = pose_keypoint_artifact.get('filename')
    return encrypted


def decrypt_secure_input(job_input):
    secure = job_input.get('_secure')
    if not secure:
        return job_input

    if secure.get('binding'):
        job_input['__secure_binding'] = secure.get('binding')

    if secure.get('wrapped_key') and secure.get('binding'):
        payload = decrypt_structured_envelope(secure)
    else:
        key = decode_encryption_key()
        if not key:
            raise Exception("Secure payload received but FIELD_ENC_KEY_B64 is missing")

        try:
            nonce = base64.b64decode(secure['nonce'])
            ciphertext = base64.b64decode(secure['ciphertext'])
            aad = b'engui:zimage:v1'
            plaintext = AESGCM(key).decrypt(nonce, ciphertext, aad)
            payload = json.loads(plaintext.decode('utf-8'))
        except Exception as error:
            raise Exception(f"Failed to decrypt secure payload: {error}")

    if 'regional' in payload:
        job_input['regional'] = payload['regional']
        job_input['__regional_authenticated'] = True

    if 'inpaint' in payload:
        job_input['inpaint'] = payload['inpaint']
        job_input['__inpaint_authenticated'] = True

    if 'identity_edit' in payload:
        job_input['identity_edit'] = payload['identity_edit']

    if 'prompt' in payload:
        job_input['prompt'] = payload.get('prompt', '')

    if 'positive_prompt' in payload and not job_input.get('prompt'):
        job_input['prompt'] = payload.get('positive_prompt', '')

    if 'negative_prompt' in payload:
        job_input['negative_prompt'] = payload.get('negative_prompt', '')
        job_input['negativePrompt'] = payload.get('negative_prompt', '')

    if 'negativePrompt' in payload:
        job_input['negative_prompt'] = payload.get('negativePrompt', '')
        job_input['negativePrompt'] = payload.get('negativePrompt', '')

    if 'lora' in payload and isinstance(payload.get('lora'), list):
        job_input['lora'] = payload.get('lora')

    if 'lora_names' in payload:
        names = payload.get('lora_names') or []
        weights = job_input.get('lora_weights') or []
        lora = []

        for index, name in enumerate(names):
            weight = 1.0
            if isinstance(weights, list) and index < len(weights):
                try:
                    weight = float(weights[index])
                except Exception:
                    weight = 1.0

            if name:
                lora.append([name, weight])

        if lora:
            job_input['lora'] = lora

    # Prevent accidental leakage in downstream logs/processing
    job_input.pop('_secure', None)

    return job_input


def parse_bool_flag(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ('1', 'true', 'yes', 'on', 'enable', 'enabled')
    return bool(value)


def to_nearest_multiple_of_16(value):
    """주어진 값을 가장 가까운 16의 배수로 보정, 최소 16 보장"""
    try:
        numeric_value = float(value)
    except Exception:
        raise Exception(f"width/height 값이 숫자가 아닙니다: {value}")
    adjusted = int(round(numeric_value / 16.0) * 16)
    if adjusted < 16:
        adjusted = 16
    return adjusted

def process_input(input_data, temp_dir, output_filename, input_type):
    """입력 데이터를 처리하여 파일 경로를 반환하는 함수"""
    if input_type == "path":
        # 경로인 경우 그대로 반환
        logger.info(f"📁 경로 입력 처리: {input_data}")
        return input_data
    elif input_type == "url":
        # URL인 경우 다운로드
        logger.info(f"🌐 URL 입력 처리: {input_data}")
        os.makedirs(temp_dir, exist_ok=True)
        file_path = os.path.abspath(os.path.join(temp_dir, output_filename))
        return download_file_from_url(input_data, file_path)
    elif input_type == "base64":
        # Base64인 경우 디코딩하여 저장
        logger.info(f"🔢 Base64 입력 처리")
        return save_base64_to_file(input_data, temp_dir, output_filename)
    else:
        raise Exception(f"지원하지 않는 입력 타입: {input_type}")

        
def download_file_from_url(url, output_path):
    """URL에서 파일을 다운로드하는 함수"""
    try:
        # wget을 사용하여 파일 다운로드
        result = subprocess.run([
            'wget', '-O', output_path, '--no-verbose', url
        ], capture_output=True, text=True)
        
        if result.returncode == 0:
            logger.info(f"✅ URL에서 파일을 성공적으로 다운로드했습니다: {url} -> {output_path}")
            return output_path
        else:
            logger.error(f"❌ wget 다운로드 실패: {result.stderr}")
            raise Exception(f"URL 다운로드 실패: {result.stderr}")
    except subprocess.TimeoutExpired:
        logger.error("❌ 다운로드 시간 초과")
        raise Exception("다운로드 시간 초과")
    except Exception as e:
        logger.error(f"❌ 다운로드 중 오류 발생: {e}")
        raise Exception(f"다운로드 중 오류 발생: {e}")


def save_base64_to_file(base64_data, temp_dir, output_filename):
    """Base64 데이터를 파일로 저장하는 함수"""
    try:
        # Base64 문자열 디코딩
        decoded_data = base64.b64decode(base64_data)
        
        # 디렉토리가 존재하지 않으면 생성
        os.makedirs(temp_dir, exist_ok=True)
        
        # 파일로 저장
        file_path = os.path.abspath(os.path.join(temp_dir, output_filename))
        with open(file_path, 'wb') as f:
            f.write(decoded_data)
        
        logger.info(f"✅ Base64 입력을 '{file_path}' 파일로 저장했습니다.")
        return file_path
    except (binascii.Error, ValueError) as e:
        logger.error(f"❌ Base64 디코딩 실패: {e}")
        raise Exception(f"Base64 디코딩 실패: {e}")
    
def upload_to_r2(image_data, file_name):
    """
    이미지 데이터를 Cloudflare R2에 업로드하고 URL을 반환합니다.
    환경변수 R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET_NAME이 필요합니다.
    """
    try:
        account_id = os.environ.get('R2_ACCOUNT_ID')
        access_key = os.environ.get('R2_ACCESS_KEY_ID')
        secret_key = os.environ.get('R2_SECRET_ACCESS_KEY')
        bucket_name = os.environ.get('R2_BUCKET_NAME')
        custom_domain = os.environ.get('R2_CUSTOM_DOMAIN')

        if not all([account_id, access_key, secret_key, bucket_name]):
            logger.error("R2 업로드를 위한 환경변수가 설정되지 않았습니다.")
            return None

        s3_client = boto3.client(
            's3',
            endpoint_url=f'https://{account_id}.r2.cloudflarestorage.com',
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key
        )

        # Base64 디코딩
        if isinstance(image_data, str):
            try:
                image_bytes = base64.b64decode(image_data)
            except binascii.Error:
                image_bytes = image_data.encode('utf-8')
        else:
            image_bytes = image_data

        s3_client.put_object(
            Bucket=bucket_name,
            Key=file_name,
            Body=image_bytes,
            ContentType='image/png'
        )
        
        if custom_domain:
            url = f"{custom_domain}/{file_name}"
            # http/https prefix check
            if not url.startswith("http"):
                 url = f"https://{url}"
            logger.info(f"✅ R2 업로드 성공 (Public URL): {url}")
            return url
        else:
            # Custom Domain이 없는 경우 Presigned URL 생성 (1시간 유효)
            try:
                url = s3_client.generate_presigned_url(
                    ClientMethod='get_object',
                    Params={'Bucket': bucket_name, 'Key': file_name},
                    ExpiresIn=3600
                )
                logger.info(f"✅ R2 업로드 성공 (Presigned URL): {url}")
                return url
            except Exception as e:
                logger.error(f"❌ Presigned URL 생성 실패: {e}")
                return None

    except Exception as e:
        logger.error(f"❌ R2 업로드 중 오류 발생: {e}")
        return None

def queue_prompt(prompt):
    url = f"http://{server_address}:8188/prompt"
    logger.info(f"Queueing prompt to: {url}")
    p = {"prompt": prompt, "client_id": client_id}
    data = json.dumps(p).encode('utf-8')
    req = urllib.request.Request(url, data=data)
    try:
        return json.loads(urllib.request.urlopen(req).read())
    except urllib.error.HTTPError as error:
        # Report graph validation codes, never prompt text or submitted input values.
        try:
            failure = json.loads(error.read())
            codes = [f"{node}:{item.get('type', 'invalid')}" for node, detail in failure.get('node_errors', {}).items() for item in detail.get('errors', [])]
        except Exception:
            codes = []
        raise RuntimeError(f"ComfyUI rejected graph (HTTP {error.code}); node errors: {', '.join(codes) or 'unavailable'}") from None

def get_image(filename, subfolder, folder_type):
    url = f"http://{server_address}:8188/view"
    logger.info(f"Getting image from: {url}")
    data = {"filename": filename, "subfolder": subfolder, "type": folder_type}
    url_values = urllib.parse.urlencode(data)
    with urllib.request.urlopen(f"{url}?{url_values}") as response:
        return response.read()

def get_history(prompt_id):
    url = f"http://{server_address}:8188/history/{prompt_id}"
    logger.info(f"Getting history from: {url}")
    with urllib.request.urlopen(url) as response:
        return json.loads(response.read())

def get_comfy_file(filename, subfolder, folder_type):
    url = f"http://{server_address}:8188/view"
    logger.info(f"Getting file from: {url}")
    data = {"filename": filename, "subfolder": subfolder, "type": folder_type}
    url_values = urllib.parse.urlencode(data)
    with urllib.request.urlopen(f"{url}?{url_values}") as response:
        return response.read()


def get_outputs(ws, prompt):
    prompt_id = queue_prompt(prompt)['prompt_id']
    output_images = {}
    output_artifacts = {}
    while True:
        out = ws.recv()
        if isinstance(out, str):
            message = json.loads(out)
            if message['type'] == 'executing':
                data = message['data']
                if data['node'] is None and data['prompt_id'] == prompt_id:
                    break
        else:
            continue

    history = get_history(prompt_id)[prompt_id]
    for node_id in history['outputs']:
        node_output = history['outputs'][node_id]
        images_output = []
        artifacts_output = {}
        if 'images' in node_output:
            for image in node_output['images']:
                image_data = get_image(image['filename'], image['subfolder'], image['type'])
                # bytes 객체를 base64로 인코딩하여 JSON 직렬화 가능하게 변환
                if isinstance(image_data, bytes):
                    import base64
                    image_data = base64.b64encode(image_data).decode('utf-8')
                images_output.append(image_data)
        for output_key, output_value in node_output.items():
            if output_key == 'images':
                continue
            artifacts_output[output_key] = output_value
        output_images[node_id] = images_output
        if artifacts_output:
            output_artifacts[node_id] = artifacts_output

    return output_images, output_artifacts, prompt_id


def get_warmup_workflow_path():
    return 'workflow/krea2.json'


def configure_warmup_prompt(prompt):
    warmup_text = 'A simple studio portrait.'
    warmup_width = 128
    warmup_height = 128
    warmup_steps = 1
    warmup_cfg = 1

    for node in prompt.values():
        inputs = node.get('inputs', {})
        class_type = node.get('class_type')

        if class_type == 'CLIPTextEncode' and 'text' in inputs:
            inputs['text'] = warmup_text
        if 'width' in inputs and 'height' in inputs:
            inputs['width'] = warmup_width
            inputs['height'] = warmup_height
        if class_type == 'KSampler':
            if 'seed' in inputs:
                inputs['seed'] = 1
            if 'steps' in inputs:
                inputs['steps'] = warmup_steps
            if 'cfg' in inputs:
                inputs['cfg'] = warmup_cfg
        if class_type == 'SaveImage' and 'filename_prefix' in inputs:
            inputs['filename_prefix'] = 'warmup'

    return prompt


def run_comfy_warmup():
    workflow_path = get_warmup_workflow_path()
    prompt_id = None
    ws = None
    started_at = time.time()
    logger.info(f'Starting ComfyUI warmup with workflow: {workflow_path}')

    try:
        prompt = configure_warmup_prompt(load_workflow(workflow_path))
        ws = websocket.WebSocket()
        ws.connect(f'ws://{server_address}:8188/ws?clientId={client_id}')
        _, _, prompt_id = get_outputs(ws, prompt)
        logger.info(f'ComfyUI warmup completed in {time.time() - started_at:.2f}s')
    finally:
        if ws:
            try:
                ws.close()
            except Exception:
                pass
        if prompt_id:
            try:
                cleanup_script = os.getenv('FINISH_CLEANUP_SCRIPT', '/scripts/finish_cleanup.sh')
                if os.path.exists(cleanup_script):
                    subprocess.run([
                        cleanup_script,
                        prompt_id
                    ], check=False, env={**os.environ, 'COMFY_BASE_URL': f'http://{server_address}:8188'})
            except Exception as cleanup_error:
                logger.warning(f'Warmup cleanup warning: {cleanup_error}')


def get_images(ws, prompt):
    output_images, _output_artifacts, prompt_id = get_outputs(ws, prompt)
    return output_images, prompt_id

def load_workflow(workflow_path):
    """워크플로우 파일을 로드하는 함수"""
    # 상대 경로인 경우 현재 파일 기준으로 절대 경로 변환
    if not os.path.isabs(workflow_path):
        current_dir = os.path.dirname(os.path.abspath(__file__))
        workflow_path = os.path.join(current_dir, workflow_path)
    with open(workflow_path, 'r', encoding='utf-8') as file:
        return json.load(file)


def find_pose_keypoint_json(task_id=None):
    runtime_root = os.getenv('RUNTIME_ROOT', '/dev/shm/comfy-runtime')
    candidate_dirs = [
        os.path.join(runtime_root, 'output'),
        '/ComfyUI/output',
    ]
    if task_id:
        candidate_dirs.insert(0, os.path.abspath(task_id))

    candidates = []
    for directory in candidate_dirs:
        if not os.path.isdir(directory):
            continue
        for root, _dirs, files in os.walk(directory):
            for file_name in files:
                lower = file_name.lower()
                if lower.endswith('.json') and ('pose' in lower or 'keypoint' in lower or 'kps' in lower):
                    path = os.path.join(root, file_name)
                    try:
                        candidates.append((os.path.getmtime(path), path))
                    except OSError:
                        pass

    if not candidates:
        return None

    _mtime, path = sorted(candidates, reverse=True)[0]
    with open(path, 'r', encoding='utf-8') as file:
        return {
            'filename': os.path.basename(path),
            'json': json.load(file),
        }


def normalize_lora_entries(job_input):
    raw_lora_list = job_input.get('lora', []) if isinstance(job_input.get('lora'), list) else []
    normalized = []

    for entry in raw_lora_list:
        if not isinstance(entry, list) or len(entry) < 2:
            raise Exception('LoRA format is invalid. Each entry must be [filename, strength].')

        lora_name = str(entry[0]).strip()
        if not lora_name:
            raise Exception('LoRA filename must be a non-empty string.')

        try:
            strength = float(entry[1])
        except (TypeError, ValueError):
            raise Exception(f'LoRA strength for {lora_name} must be numeric.')

        normalized.append([lora_name, strength])

    return normalized


def is_path_inside(path, root):
    try:
        common = os.path.commonpath([os.path.realpath(path), os.path.realpath(root)])
        return common == os.path.realpath(root)
    except ValueError:
        return False


def resolve_lora_source_path(lora_name):
    source_roots = [os.path.abspath(root) for root in LORA_SOURCE_ROOTS]
    requested_path = os.path.realpath(lora_name) if os.path.isabs(lora_name) else None

    if requested_path:
        for root in source_roots:
            if is_path_inside(requested_path, root) and os.path.isfile(requested_path):
                if is_path_inside(requested_path, LORA_CACHE_ROOT):
                    return requested_path
                return requested_path
        raise Exception('LoRA path must be inside configured LoRA source roots.')

    for root in source_roots:
        candidate = os.path.realpath(os.path.join(root, lora_name))
        if not is_path_inside(candidate, root):
            raise Exception('LoRA filename must not escape configured LoRA source roots.')
        if os.path.isfile(candidate):
            return candidate

    raise Exception('LoRA file was not found in configured LoRA source roots.')


def build_lora_cache_name(source_path):
    source_stat = os.stat(source_path)
    source_identity = '\0'.join([
        os.path.realpath(source_path),
        str(source_stat.st_size),
        str(source_stat.st_mtime_ns),
    ])
    digest = hashlib.sha256(source_identity.encode('utf-8')).hexdigest()[:32]
    extension = os.path.splitext(source_path)[1] or '.safetensors'
    return f'lora_{digest}{extension}', source_stat.st_size


def stage_lora_to_local_cache(lora_name):
    source_path = resolve_lora_source_path(lora_name)

    if is_path_inside(source_path, LORA_CACHE_ROOT):
        return os.path.relpath(source_path, '/ComfyUI/models/loras')

    cache_file_name, source_size = build_lora_cache_name(source_path)
    cache_path = os.path.join(LORA_CACHE_ROOT, cache_file_name)
    staged_lora_name = os.path.join(LORA_CACHE_RELATIVE_DIR, cache_file_name)

    os.makedirs(LORA_CACHE_ROOT, exist_ok=True)

    if os.path.isfile(cache_path) and os.path.getsize(cache_path) == source_size:
        logger.info(f'LoRA cache hit: id={cache_file_name}, size_bytes={source_size}')
        return staged_lora_name

    copy_started = time.time()
    temp_path = f'{cache_path}.tmp.{uuid.uuid4().hex}'
    try:
        shutil.copyfile(source_path, temp_path)
        os.replace(temp_path, cache_path)
    finally:
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            pass

    elapsed = max(time.time() - copy_started, 0.001)
    throughput = (source_size / 1024 / 1024) / elapsed
    logger.info(
        f'LoRA cache miss: id={cache_file_name}, size_bytes={source_size}, '
        f'copy_seconds={elapsed:.3f}, throughput_mbps={throughput:.2f}'
    )
    return staged_lora_name


def stage_lora_entries(lora_entries):
    staged = []

    for lora_name, strength in lora_entries:
        staged.append([stage_lora_to_local_cache(lora_name), strength])

    return staged


def apply_dynamic_loras_to_model_chain(prompt, lora_entries, model_loader_node_id, consumer_node_id, consumer_input='model', base_node_id=3500, placeholder_node_ids=None):
    if not lora_entries:
        return prompt

    if model_loader_node_id not in prompt or consumer_node_id not in prompt:
        raise Exception('LoRA workflow is missing expected model nodes.')

    for node_id in placeholder_node_ids or []:
        prompt.pop(node_id, None)

    previous_model_binding = [model_loader_node_id, 0]

    for index, (lora_name, strength) in enumerate(lora_entries):
        node_id = str(base_node_id + index)
        prompt[node_id] = {
            'inputs': {
                'lora_name': lora_name,
                'strength_model': strength,
                'model': previous_model_binding,
            },
            'class_type': 'LoraLoaderModelOnly',
            '_meta': {
                'title': f'LoRA Loader {index + 1}'
            }
        }
        previous_model_binding = [node_id, 0]

    prompt[consumer_node_id]['inputs'][consumer_input] = previous_model_binding
    return prompt


def apply_dynamic_loras_to_workflow(prompt, lora_entries):
    return apply_dynamic_loras_to_model_chain(
        prompt,
        lora_entries,
        model_loader_node_id='59:28',
        consumer_node_id='59:11',
        consumer_input='model',
        base_node_id=3500,
        placeholder_node_ids=['59:35'],
    )


def apply_dynamic_loras_to_control_workflow(prompt, lora_entries):
    return apply_dynamic_loras_to_model_chain(
        prompt,
        lora_entries,
        model_loader_node_id='70:46',
        consumer_node_id='70:60',
        consumer_input='model',
        base_node_id=4500,
    )


def apply_dynamic_loras_to_i2i_workflow(prompt, lora_entries):
    return apply_dynamic_loras_to_model_chain(
        prompt,
        lora_entries,
        model_loader_node_id='59:28',
        consumer_node_id='59:11',
        consumer_input='model',
        base_node_id=5500,
        placeholder_node_ids=['59:35'],
    )


def apply_dynamic_loras_to_krea2_workflow(prompt, lora_entries):
    return apply_dynamic_loras_to_model_chain(
        prompt,
        lora_entries,
        model_loader_node_id='28',
        consumer_node_id='3',
        consumer_input='model',
        base_node_id=6500,
    )


def cleanup_runtime_artifacts(task_id):
    """Cleanup endpoint-local artifacts after each task."""
    paths_to_clean = [
        os.path.abspath(task_id),
        '/ComfyUI/input',
        '/ComfyUI/output',
        '/ComfyUI/temp',
    ]

    for target in paths_to_clean:
        try:
            if not os.path.exists(target):
                continue

            # Remove contents only for shared ComfyUI dirs
            if target in ['/ComfyUI/input', '/ComfyUI/output', '/ComfyUI/temp']:
                for name in os.listdir(target):
                    path = os.path.join(target, name)
                    if os.path.isdir(path):
                        shutil.rmtree(path, ignore_errors=True)
                    else:
                        try:
                            os.remove(path)
                        except FileNotFoundError:
                            pass
            else:
                if os.path.isdir(target):
                    shutil.rmtree(target, ignore_errors=True)
                elif os.path.isfile(target):
                    os.remove(target)
        except Exception as cleanup_error:
            logger.warning(f"Cleanup warning for {target}: {cleanup_error}")

def collect_db_snapshot():
    runtime_root = os.getenv('RUNTIME_ROOT', '/dev/shm/comfy-runtime')
    db_paths = {
        'runtime': os.path.join(runtime_root, 'user', 'comfyui.db'),
        'legacy': '/ComfyUI/user/comfyui.db'
    }

    snapshot = {}
    for key, db_path in db_paths.items():
        try:
            if os.path.exists(db_path):
                snapshot[key] = {
                    'exists': True,
                    'size': os.path.getsize(db_path)
                }
            else:
                snapshot[key] = {
                    'exists': False,
                    'size': 0
                }
        except Exception as e:
            snapshot[key] = {'error': e.__class__.__name__}

    return snapshot


def diff_db_snapshot(before, after):
    out = {}
    for key in set(before.keys()) | set(after.keys()):
        b = before.get(key, {})
        a = after.get(key, {})
        out[key] = {
            'before': b,
            'after': a,
        }
        if isinstance(b, dict) and isinstance(a, dict) and 'size' in b and 'size' in a:
            out[key]['size_delta'] = a['size'] - b['size']
    return out

def collect_cleanup_state():
    """Collect post-cleanup state summary for logging."""
    state = {
        'history_count': None,
        'files': {},
        'db': {}
    }

    try:
        url = f"http://{server_address}:8188/history"
        with urllib.request.urlopen(url, timeout=5) as response:
            history = json.loads(response.read())
        state['history_count'] = len(history) if isinstance(history, dict) else -1
    except Exception as e:
        state['history_count'] = f"error:{e.__class__.__name__}"

    runtime_root = os.getenv('RUNTIME_ROOT', '/dev/shm/comfy-runtime')
    for folder in ['input', 'output', 'temp']:
        path = os.path.join(runtime_root, folder)
        try:
            state['files'][folder] = len(os.listdir(path)) if os.path.isdir(path) else 'missing'
        except Exception as e:
            state['files'][folder] = f"error:{e.__class__.__name__}"

    db_paths = {
        'runtime': os.path.join(runtime_root, 'user', 'comfyui.db'),
        'legacy': '/ComfyUI/user/comfyui.db'
    }
    for key, db_path in db_paths.items():
        try:
            if os.path.exists(db_path):
                state['db'][key] = {'exists': True, 'size': os.path.getsize(db_path)}
            else:
                state['db'][key] = {'exists': False}
        except Exception as e:
            state['db'][key] = {'error': e.__class__.__name__}

    return state

def handler(job):
    job_input = job.get("input", {})
    # Never trust a caller-provided marker; only decryption can set it.
    job_input.pop('__regional_authenticated', None)
    job_input.pop('__inpaint_authenticated', None)
    job_input = decrypt_secure_input(job_input)

    logger.info(f"Received job input (masked): {mask_job_input_for_log(job_input)}")
    task_id = f"task_{uuid.uuid4()}"
    task_dir = comfy_input_directory(task_id)
    prompt_id = None
    db_snapshot_before = collect_db_snapshot()

    try:

            transport_request = get_transport_request(job_input)
            task_mode_values = [
                str(job_input.get('mode') or '').strip().lower(),
                str(job_input.get('task') or '').strip().lower(),
                str(job_input.get('task_type') or job_input.get('taskType') or '').strip().lower(),
            ]
            task_mode = next((value for value in task_mode_values if value), '')
            is_openpose_extract = any(value in ('openpose_extract', 'pose_extract', 'extract_openpose', 'extract_pose') for value in task_mode_values)
            is_regional = 'regional' in task_mode_values or 'regional' in job_input
            is_identity_edit = 'identity_edit' in task_mode_values
            is_inpaint = 'inpaint' in job_input or any(value in ('inpaint', 'masked_image_edit') for value in task_mode_values)
            is_i2i = is_inpaint or any(value in ('i2i', 'image_to_image', 'image-to-image', 'img2img') for value in task_mode_values)
            if is_identity_edit and (is_i2i or is_openpose_extract):
                raise ValueError('Conflicting Krea2 task modes')
            if is_regional and (is_identity_edit or is_openpose_extract):
                raise ValueError('Regional mode does not support Identity Edit or OpenPose')
            if is_inpaint and (not transport_request or job_input.get('return_url')):
                raise ValueError('Inpainting requires encrypted result transport')
            if not is_inpaint and get_secure_media_input(job_input, ['edit_mask']):
                raise ValueError('An edit mask requires explicit inpainting settings')
            secure_image_roles = ['init_image', 'source_image', 'image'] if (is_i2i or is_identity_edit) else ['condition_image', 'source_image', 'image']
            secure_condition_image = get_secure_media_input(job_input, secure_image_roles)

            # condition/source/init 이미지 입력 처리 (mode determines whether the image is ControlNet or I2I init image)
            condition_image_path = None
            if secure_condition_image:
                condition_image_path = decrypt_media_input_to_file(
                    secure_condition_image,
                    os.path.join(task_dir, 'condition_image' + {'image/png': '.png', 'image/jpeg': '.jpg', 'image/webp': '.webp'}.get(secure_condition_image.get('mime'), '.png'))
                )
                logger.info('Using secure media_inputs condition image')
            elif "condition_image" in job_input:
                # condition_image 파라미터가 제공된 경우, 자동으로 타입 감지
                condition_image_data = job_input["condition_image"]
                if isinstance(condition_image_data, str):
                    if condition_image_data.startswith("http://") or condition_image_data.startswith("https://"):
                        condition_image_path = process_input(condition_image_data, task_dir, "condition_image.jpg", "url")
                    elif os.path.exists(condition_image_data) or condition_image_data.startswith("/"):
                        condition_image_path = process_input(condition_image_data, task_dir, "condition_image.jpg", "path")
                    else:
                        # Base64로 간주
                        condition_image_path = process_input(condition_image_data, task_dir, "condition_image.jpg", "base64")
                else:
                    raise Exception("condition_image 파라미터는 문자열이어야 합니다.")
            elif "condition_image_path" in job_input:
                condition_image_path = process_input(job_input["condition_image_path"], task_dir, "condition_image.jpg", "path")
            elif "condition_image_url" in job_input:
                condition_image_path = process_input(job_input["condition_image_url"], task_dir, "condition_image.jpg", "url")
            elif "condition_image_base64" in job_input:
                condition_image_path = process_input(job_input["condition_image_base64"], task_dir, "condition_image.jpg", "base64")
            elif "init_image" in job_input:
                init_image_data = job_input["init_image"]
                if isinstance(init_image_data, str):
                    if init_image_data.startswith("http://") or init_image_data.startswith("https://"):
                        condition_image_path = process_input(init_image_data, task_dir, "init_image.jpg", "url")
                    elif os.path.exists(init_image_data) or init_image_data.startswith("/"):
                        condition_image_path = process_input(init_image_data, task_dir, "init_image.jpg", "path")
                    else:
                        condition_image_path = process_input(init_image_data, task_dir, "init_image.jpg", "base64")
                else:
                    raise Exception("init_image must be a string.")
            elif "init_image_path" in job_input:
                condition_image_path = process_input(job_input["init_image_path"], task_dir, "init_image.jpg", "path")
            elif "init_image_url" in job_input:
                condition_image_path = process_input(job_input["init_image_url"], task_dir, "init_image.jpg", "url")
            elif "init_image_base64" in job_input:
                condition_image_path = process_input(job_input["init_image_base64"], task_dir, "init_image.jpg", "base64")
            elif "source_image" in job_input:
                source_image_data = job_input["source_image"]
                if isinstance(source_image_data, str):
                    if source_image_data.startswith("http://") or source_image_data.startswith("https://"):
                        condition_image_path = process_input(source_image_data, task_dir, "source_image.jpg", "url")
                    elif os.path.exists(source_image_data) or source_image_data.startswith("/"):
                        condition_image_path = process_input(source_image_data, task_dir, "source_image.jpg", "path")
                    else:
                        condition_image_path = process_input(source_image_data, task_dir, "source_image.jpg", "base64")
                else:
                    raise Exception("source_image must be a string.")
            elif "image" in job_input and (is_openpose_extract or is_i2i):
                image_data = job_input["image"]
                if isinstance(image_data, str):
                    if image_data.startswith("http://") or image_data.startswith("https://"):
                        condition_image_path = process_input(image_data, task_dir, "source_image.jpg", "url")
                    elif os.path.exists(image_data) or image_data.startswith("/"):
                        condition_image_path = process_input(image_data, task_dir, "source_image.jpg", "path")
                    else:
                        condition_image_path = process_input(image_data, task_dir, "source_image.jpg", "base64")
                else:
                    raise Exception("image must be a string for openpose extraction or i2i.")
            elif "source_image_path" in job_input:
                condition_image_path = process_input(job_input["source_image_path"], task_dir, "source_image.jpg", "path")
            elif "source_image_url" in job_input:
                condition_image_path = process_input(job_input["source_image_url"], task_dir, "source_image.jpg", "url")
            elif "source_image_base64" in job_input:
                condition_image_path = process_input(job_input["source_image_base64"], task_dir, "source_image.jpg", "base64")

            if is_openpose_extract and not condition_image_path:
                raise Exception("openpose_extract requires source_image, image, condition_image, or a *_path/url/base64 variant.")
            if (is_i2i or is_identity_edit) and not condition_image_path:
                raise Exception("i2i requires source_image, init_image, image, condition_image, or a *_path/url/base64 variant.")

            if is_openpose_extract or (condition_image_path and not is_i2i and not is_identity_edit):
                raise ValueError("Krea2 supports text or i2i, not ControlNet/OpenPose. Use explicit mode=i2i for an init image.")

            edit_mask_path = None
            if is_inpaint:
                edit_mask_path = prepare_inpaint(job_input, task_dir, condition_image_path,
                                                 job_input.get('width', 1024), job_input.get('height', 1024),
                                                 decrypt_media_input_to_file)

            if is_mock_secure_flow_enabled():
                if is_inpaint:
                    raise ValueError('Inpainting cannot use the mock generation shortcut')
                logger.info('Mock secure flow is enabled, skipping ComfyUI execution and returning synthetic transport result')
                return build_mock_secure_response(job, job_input, transport_request, task_id)

            # LoRA 확인
            lora_list = normalize_lora_entries(job_input)
            if lora_list:
                lora_list = stage_lora_entries(lora_list)
            has_lora = len(lora_list) > 0

            # 워크플로우 파일 선택 (우선순위: openpose_extract > i2i > condition_image > lora > 기본)
            if is_identity_edit:
                workflow_file = None
                logger.info("Using Krea2 Identity Edit workflow")
            elif is_openpose_extract:
                workflow_file = "workflow/openpose_extract.json"
                logger.info(f"Using OpenPose extract workflow: {workflow_file}")
            elif is_i2i:
                workflow_file = "workflow/krea2_i2i.json"
                logger.info(f"Using I2I workflow: {workflow_file}")
            elif condition_image_path:
                workflow_file = "workflow/z_image_control.json"
                logger.info(f"Using control workflow: {workflow_file}")
            elif has_lora:
                workflow_file = "workflow/krea2.json"
                logger.info(f"Using Krea2 LoRA workflow: {workflow_file}")
            else:
                workflow_file = "workflow/krea2.json"
                logger.info(f"Using Krea2 text-only workflow: {workflow_file}")

            prompt = {} if is_identity_edit else load_workflow(workflow_file)

            # 공통 설정
            prompt_text = job_input.get("prompt", "")
            seed = job_input.get("seed", 533303727624653)
            steps = job_input.get("steps", 8)
            cfg = job_input.get("cfg", 1.0)
            width = job_input.get("width", 1024)
            height = job_input.get("height", 1024)
            negative_prompt = job_input.get("negative_prompt", job_input.get("negativePrompt", ""))
            try:
                denoise = float(job_input.get("denoise", 0.35))
            except (TypeError, ValueError):
                raise Exception("denoise must be numeric.")
            if not math.isfinite(denoise) or not 0.0 <= denoise <= 1.0:
                raise ValueError("denoise must be a finite number in [0, 1].")
    
            # 해상도(폭/높이) 16배수 보정
            adjusted_width = to_nearest_multiple_of_16(width)
            adjusted_height = to_nearest_multiple_of_16(height)
            if adjusted_width != width:
                logger.info(f"Width adjusted to nearest multiple of 16: {width} -> {adjusted_width}")
            if adjusted_height != height:
                logger.info(f"Height adjusted to nearest multiple of 16: {height} -> {adjusted_height}")

            if is_identity_edit:
                identity = job_input.get('identity_edit', {})
                if not isinstance(identity, dict) or set(identity) - {'ref_boost', 'grounding_px', 'identity_strength'}:
                    raise ValueError('Invalid identity_edit settings')
                if float(cfg) != 1.0:
                    raise ValueError('Krea2 Turbo Identity Edit requires cfg=1')
                prompt = build_identity_edit(
                    image_path=condition_image_path, prompt=prompt_text,
                    seed=seed, steps=steps, width=width, height=height,
                    generation_loras=lora_list, **identity)
                prompt['13']['inputs']['filename_prefix'] = task_id
                logger.info('Using Krea2 Identity Edit v1.2 workflow')
            elif is_openpose_extract:
                # openpose_extract.json 워크플로우 설정
                # 노드 1: LoadImage (source photo)
                prompt["1"]["inputs"]["image"] = condition_image_path

                openpose_resolution = job_input.get("openpose_resolution", job_input.get("openposeResolution", 1024))
                prompt["2"]["inputs"]["resolution"] = int(openpose_resolution)

                if "detect_hand" in job_input:
                    prompt["2"]["inputs"]["detect_hand"] = "enable" if parse_bool_flag(job_input["detect_hand"]) else "disable"
                if "detect_face" in job_input:
                    prompt["2"]["inputs"]["detect_face"] = "enable" if parse_bool_flag(job_input["detect_face"]) else "disable"
                if "detect_body" in job_input:
                    prompt["2"]["inputs"]["detect_body"] = "enable" if parse_bool_flag(job_input["detect_body"]) else "disable"

                logger.info("OpenPose extraction workflow configured: source_image=...")
            elif is_i2i:
                prompt = configure_i2i(
                    prompt, image_path=condition_image_path, prompt=prompt_text,
                    seed=seed, steps=steps, cfg=cfg, width=adjusted_width,
                    height=adjusted_height, denoise=denoise, negative_prompt=negative_prompt,
                )
                if has_lora:
                    prompt = apply_dynamic_loras_to_krea2_workflow(prompt, lora_list)
                if edit_mask_path:
                    prompt = configure_inpaint(prompt, edit_mask_path)
                logger.info(f"Krea2 I2I workflow configured with {len(lora_list)} LoRA node(s)")
            elif condition_image_path:
                # z_image_control.json 워크플로우 설정
                # 노드 58: LoadImage (condition 이미지)
                prompt["58"]["inputs"]["image"] = condition_image_path
        
                # 노드 70:45: CLIPTextEncode (프롬프트)
                prompt["70:45"]["inputs"]["text"] = prompt_text
        
                # 노드 70:44: KSampler (seed, steps, cfg)
                prompt["70:44"]["inputs"]["seed"] = seed
                prompt["70:44"]["inputs"]["steps"] = steps
                prompt["70:44"]["inputs"]["cfg"] = cfg
        
                # OpenPose/control maps are passed directly to the ControlNet node.
                # Do not run Canny here: pose maps encode body layout in their own colors/lines.
        
                # 노드 70:60: QwenImageDiffsynthControlnet (strength) - 선택적
                controlnet_strength = job_input.get("controlnet_strength", job_input.get("controlnetStrength"))
                if controlnet_strength is not None:
                    prompt["70:60"]["inputs"]["strength"] = float(controlnet_strength)

                if has_lora:
                    prompt = apply_dynamic_loras_to_control_workflow(prompt, lora_list)
                    logger.info(f"Control workflow configured with {len(lora_list)} LoRA node(s)")
        
                # 노드 70:41: EmptySD3LatentImage는 70:69에서 control image 크기를 가져오므로 설정 불필요
        
                logger.info("OpenPose/control workflow configured: condition_image=..., prompt=...")
            elif has_lora:
                # krea2.json workflow settings
                prompt["27"]["inputs"]["text"] = prompt_text

                prompt["13"]["inputs"]["width"] = adjusted_width
                prompt["13"]["inputs"]["height"] = adjusted_height

                prompt["3"]["inputs"]["seed"] = seed
                prompt["3"]["inputs"]["steps"] = steps
                prompt["3"]["inputs"]["cfg"] = cfg

                prompt = apply_dynamic_loras_to_krea2_workflow(prompt, lora_list)

                logger.info(f"Krea2 LoRA workflow configured with {len(lora_list)} LoRA node(s)")
            else:
                # krea2.json workflow settings
                prompt["27"]["inputs"]["text"] = prompt_text
        
                prompt["3"]["inputs"]["seed"] = seed
                prompt["3"]["inputs"]["steps"] = steps
                prompt["3"]["inputs"]["cfg"] = cfg
        
                prompt["13"]["inputs"]["width"] = adjusted_width
                prompt["13"]["inputs"]["height"] = adjusted_height
        
                logger.info("Krea2 text-only workflow configured: prompt=...")

            ws_url = f"ws://{server_address}:8188/ws?clientId={client_id}"
            logger.info(f"Connecting to WebSocket: {ws_url}")
    
            # 먼저 HTTP 연결이 가능한지 확인
            http_url = f"http://{server_address}:8188/"
            logger.info(f"Checking HTTP connection to: {http_url}")
    
            # Fail quickly if ComfyUI died after worker startup.
            max_http_attempts = 5
            for http_attempt in range(max_http_attempts):
                try:
                    import urllib.request
                    response = urllib.request.urlopen(http_url, timeout=5)
                    logger.info(f"HTTP 연결 성공 (시도 {http_attempt+1})")
                    break
                except Exception as e:
                    logger.warning(f"HTTP 연결 실패 (시도 {http_attempt+1}/{max_http_attempts}): {e}")
                    if http_attempt == max_http_attempts - 1:
                        raise Exception("ComfyUI 서버에 연결할 수 없습니다. 서버가 실행 중인지 확인하세요.")
                    time.sleep(1)
    
            if is_regional:
                if negative_prompt:
                    raise ValueError('Regional generation requires no negative prompt')
                regions = prepare_regions(job_input, task_dir, width, height,
                                          decrypt_media_input_to_file, stage_lora_entries)
                prompt = configure_regional(prompt, regions)
                logger.info("Using Krea2 regional workflow with %d regions", len(regions))

            ws = websocket.WebSocket()
            max_attempts = 3
            for attempt in range(max_attempts):
                try:
                    ws.connect(ws_url)
                    logger.info(f"웹소켓 연결 성공 (시도 {attempt+1})")
                    break
                except Exception as e:
                    logger.warning(f"웹소켓 연결 실패 (시도 {attempt+1}/{max_attempts}): {e}")
                    if attempt == max_attempts - 1:
                        raise Exception("웹소켓 연결 시간 초과 (3분)")
                    time.sleep(5)
            images, artifacts, prompt_id = get_outputs(ws, prompt)
            ws.close()

            # 이미지가 없는 경우 처리
            if not images:
                return {"error": "이미지를 생성할 수 없습니다.", "artifacts": artifacts}
    
            # 첫 번째 이미지 반환
            for node_id in images:
                if images[node_id]:
                    image_data = images[node_id][0]
                    if edit_mask_path:
                        image_data = base64.b64encode(composite_inpaint(base64.b64decode(image_data), condition_image_path, edit_mask_path)).decode('ascii')

                    if transport_request:
                        try:
                            secure_binding = job_input.get('__secure_binding', {}) or {}
                            media_binding = (secure_condition_image or {}).get('envelope', {}).get('binding', {}) or {}

                            job_id = secure_binding.get('job_id') or media_binding.get('job_id') or job_input.get('job_id') or job_input.get('jobId')
                            if not job_id:
                                if isinstance(job.get('id'), str) and job.get('id'):
                                    job_id = job.get('id')
                                elif isinstance(job.get('id'), dict):
                                    job_id = job.get('id').get('id') or job.get('id').get('jobId')
                            if not job_id:
                                job_id = 'unknown-job'

                            attempt_id = secure_binding.get('attempt_id') or media_binding.get('attempt_id') or job_input.get('attempt_id') or 'unknown-attempt'
                            model_id = secure_binding.get('model_id') or media_binding.get('model_id') or job_input.get('model_id') or 'krea2-turbo'
                            output_file_name = transport_request.get('output_file_name') or build_secure_result_filename(job_id, attempt_id)
                            output_path = os.path.join(
                                transport_request['output_dir'],
                                output_file_name
                            )

                            image_bytes = base64.b64decode(image_data)
                            transport_result = encrypt_result_to_transport(
                                image_bytes,
                                job_id,
                                model_id,
                                attempt_id,
                                output_path,
                                'image',
                                'image/png'
                            )

                            response_payload = {
                                'transport_result': transport_result,
                            }

                            if is_openpose_extract:
                                response_payload['task'] = 'openpose_extract'
                                response_payload['artifacts'] = artifacts

                            if job_input.get("return_url", False):
                                file_name = f"{task_id}.png"
                                image_url = upload_to_r2(image_data, file_name)
                                if image_url:
                                    response_payload["image_url"] = image_url

                            return response_payload
                        except Exception as transport_error:
                            logger.error(f'Transport result finalization failed in endpoint: {transport_error}')
                            return {
                                'transport_result': normalize_transport_failure(
                                    'TRANSPORT_RESULT_WRITE_FAILED',
                                    str(transport_error)
                                )
                            }

                    encrypted_image = encrypt_output_image(image_data)
                    response_payload = {"image_encrypted": encrypted_image}

                    if is_openpose_extract:
                        response_payload['task'] = 'openpose_extract'
                        response_payload['artifacts'] = artifacts

                    if job_input.get("return_url", False):
                        # Optional R2 upload
                        file_name = f"{task_id}.png"
                        image_url = upload_to_r2(image_data, file_name)
                        if image_url:
                            response_payload["image_url"] = image_url
                        else:
                            logger.warning("R2 upload failed; returning encrypted image only.")

                    return response_payload

            return {"error": "이미지를 찾을 수 없습니다."}
    finally:
        # Endpoint-like cleanup: remove history + runtime dirs + free memory
        try:
            cleanup_script = os.getenv('FINISH_CLEANUP_SCRIPT', '/scripts/finish_cleanup.sh')
            if os.path.exists(cleanup_script):
                subprocess.run([
                    cleanup_script,
                    prompt_id or ''
                ], check=False, env={**os.environ, 'COMFY_BASE_URL': f'http://{server_address}:8188'})
        except Exception as cleanup_script_error:
            logger.warning(f"Cleanup script warning: {cleanup_script_error}")

        cleanup_runtime_artifacts(task_dir)

        try:
            cleanup_state = collect_cleanup_state()
            db_snapshot_after = collect_db_snapshot()
            db_diff = diff_db_snapshot(db_snapshot_before, db_snapshot_after)
            logger.info(
                f"Cleanup verify: history={cleanup_state['history_count']}, "
                f"files={cleanup_state['files']}, db_diff={db_diff}"
            )
        except Exception as cleanup_verify_error:
            logger.warning(f"Cleanup verify warning: {cleanup_verify_error}")

run_comfy_warmup()
runpod.serverless.start({"handler": handler})
