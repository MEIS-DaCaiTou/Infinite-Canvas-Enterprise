"""Native locating uses one existing task, exact official host and pixel geometry."""
import base64
from io import BytesIO
import json
import os
import subprocess
import sys

from fastapi import HTTPException
from PIL import Image
import pytest

from enterprise.providers import image_text, qwen_ocr
from enterprise.tests.test_canvas_image_recovery_main import ROOT, BOOTSTRAP


@pytest.mark.parametrize('base', [
    'https://dashscope.aliyuncs.com/compatible-mode/v1',
    'https://dashscope-intl.aliyuncs.com/api/v1',
    'https://workspace.cn-beijing.maas.aliyuncs.com/compatible-mode/v1',
    'https://workspace.ap-southeast-1.maas.aliyuncs.com',
    'https://workspace.us-east-1.maas.aliyuncs.com/api/v1',
])
def test_native_endpoint_uses_the_explicitly_configured_official_host(base):
    assert qwen_ocr.endpoint({'base_url': base}) == base.split('/')[0]+'//'+base.split('/')[2]+qwen_ocr.PATH


@pytest.mark.parametrize('base', [
    'https://ai.t8star.org/v1', 'https://dashscope.aliyuncs.com.example/v1',
    'https://dashscope.aliyuncs.com@other.example/compatible-mode/v1',
    'http://dashscope.aliyuncs.com/compatible-mode/v1',
    'https://dashscope.aliyuncs.com:8443/compatible-mode/v1',
    'https://workspace.unknown.maas.aliyuncs.com',
    'https://dashscope.aliyuncs.com/custom/proxy',
])
def test_native_route_never_retargets_workshop_keys_or_unrecognized_hosts(base):
    assert qwen_ocr.endpoint({'base_url': base}) is None


def native(words, *, text='positions only', finish='stop'):
    return {'output': {'choices': [{'finish_reason': finish, 'message': {'content': [
        {'text': text, 'ocr_result': {'words_info': words}},
    ]}}]}, 'usage': {'input_tokens': 100, 'output_tokens': 20, 'total_tokens': 120}}


def test_native_words_win_over_text_and_preserve_real_pixel_geometry():
    words = [{'text': '测试标题', 'rotate_rect': [100, 500, 200, 40, 90]}]
    value = json.loads(qwen_ocr.result_text(native(words), (200, 1000)))
    assert value['lines'][0]['text'] == '测试标题'
    assert value['lines'][0]['points'] == [{'x': 600, 'y': 400}, {'x': 600, 'y': 600},
                                         {'x': 400, 'y': 600}, {'x': 400, 'y': 400}]
    assert value['recognition_source']['words_info'] == words
    assert value['recognition_source']['texts'] == ['positions only']
    assert image_text.result_error(json.dumps(value), 'qwen-vl-ocr') is None


def test_native_four_vertices_are_used_without_replacing_them_by_a_rectangle():
    words = [{'text': '斜文字', 'location': [20, 40, 180, 50, 170, 90, 10, 80],
              'rotate_rect': [999, 999, 30, 30, 0]}]
    value = json.loads(qwen_ocr.result_text(native(words), (200, 1000)))
    assert value['lines'][0]['points'] == [{'x': 100, 'y': 40}, {'x': 900, 'y': 50},
                                         {'x': 850, 'y': 90}, {'x': 50, 'y': 80}]


@pytest.mark.parametrize('raw', [
    {'output': {'choices': [{'message': {'content': [{'text': 'only words, no position'}]}}]}},
    native([{'text': 'bad', 'location': [1, 2]}]),
    native([{'text': 'outside', 'location': [0, 0, 900, 0, 900, 200, 0, 200]}]),
    native([{'rotate_rect': [100, 50, 20, 20, 0]}]),
    native([], finish='length'), {'output': 'invalid'}, {'output': {'choices': [{'message': 'invalid'}]}},
])
def test_missing_truncated_or_invalid_native_positions_are_not_a_success(raw):
    assert image_text.result_error(qwen_ocr.result_text(raw, (200, 100)), 'qwen-vl-ocr')


def test_native_body_preserves_the_input_and_uses_the_dedicated_task():
    stream = BytesIO(); Image.new('RGB', (790, 1162)).save(stream, 'PNG')
    source = 'data:image/png;base64,'+base64.b64encode(stream.getvalue()).decode()
    body, size = qwen_ocr.request_body('qwen-vl-ocr-2025-11-20', source)
    assert size == (790, 1162)
    assert body['parameters'] == {'ocr_options': {'task': 'advanced_recognition'}}
    assert body['input']['messages'][0]['content'][0]['image'] == source
    assert body['input']['messages'][0]['content'][0]['enable_rotate'] is False
    assert 'text' not in body['input']['messages'][0]['content'][0]
    with pytest.raises(HTTPException): qwen_ocr.request_body('qwen-vl-ocr', 'data:image/png;base64,invalid')


@pytest.mark.parametrize('bad', [False, True])
def test_actual_task_uses_native_once_and_reopening_never_resubmits(tmp_path, bad):
    install = tmp_path/'install'; app = install/'releases/fixture'
    (app/'static').mkdir(parents=True); (app/'main.py').write_text('# fixture', encoding='utf-8')
    script = BOOTSTRAP+r'''
from PIL import Image
from io import BytesIO
import base64
provider.update(base_url='https://dashscope.aliyuncs.com/compatible-mode/v1',chat_models=['qwen-vl-ocr-2025-11-20'])
image=Image.new('RGB',(200,1000));stream=BytesIO();image.save(stream,format='PNG')
original='data:image/png;base64,'+base64.b64encode(stream.getvalue()).decode()
bad=os.environ['NATIVE_BAD']=='1'
def native_handler(request):
    calls.append((request.method,str(request.url)));body=json.loads(request.content)
    assert request.url.host=='dashscope.aliyuncs.com'
    if body.get('parameters'):
        assert request.url.path=='/api/v1/services/aigc/multimodal-generation/generation'
        assert body['parameters']['ocr_options']['task']=='advanced_recognition'
        assert body['input']['messages'][0]['content'][0]['image']==original
        part={'text':'positions only'} if bad else {'text':'positions only','ocr_result':{'words_info':[{'text':'真实文字','rotate_rect':[100,500,200,40,90]}]}}
        return httpx.Response(200,json={'request_id':'native-fixture','output':{'choices':[{'finish_reason':'stop','message':{'content':[part]}}]},'usage':{'input_tokens':100,'output_tokens':20,'total_tokens':120}},request=request)
    assert request.url.path=='/compatible-mode/v1/chat/completions'
    return httpx.Response(200,json={'choices':[{'message':{'content':'normal chat unchanged'}}]},request=request)
main.httpx.AsyncClient=lambda **kwargs:original_client(transport=httpx.MockTransport(native_handler),**kwargs)
async def check():
    payload=main.CanvasLLMRequest(provider=provider['id'],model='qwen-vl-ocr-2025-11-20',message='识别图片文字',images=[original],image_text_recognition=True)
    task=await main.create_canvas_llm_task(main.CanvasLLMTaskRequest(request_id='4'*32,**payload.model_dump()),None)
    await asyncio.gather(*main.CANVAS_TASK_RUNNERS)
    record=main.CANVAS_TASK_JOURNAL.get(task['task_id'])
    assert record['status']==('failed' if bad else 'succeeded') and not record['recovery_required']
    body=json.loads(record['result']['text'])
    assert body['recognition_source']['method']=='dashscope_advanced_recognition'
    assert body['recognition_source']['request_id']=='native-fixture'
    assert record['provider_receipts'][0]['reported_usage']['total_tokens']==120
    if not bad:assert body['lines'][0]['text']=='真实文字' and body['lines'][0]['points'][0]=={'x':600,'y':400}
    else:
        assert record['error_code'].startswith('IMAGE_TEXT_')
        assert body['recognition_source']['texts']==['positions only']
    for _ in range(3):
        returned=await main.get_canvas_llm_task(task['task_id'])
        assert returned['id']==task['task_id']
    assert len(calls)==1
    ordinary=await main.canvas_llm(main.CanvasLLMRequest(provider=provider['id'],model='qwen-vl-ocr-2025-11-20',message='普通聊天'))
    assert ordinary['text']=='normal chat unchanged' and len(calls)==2
asyncio.run(check())
'''
    result = subprocess.run([sys.executable, '-X', 'utf8', '-B', '-c', script, str(ROOT), str(install), str(tmp_path/'local')],
                            cwd=tmp_path, env={**os.environ, 'NATIVE_BAD': str(int(bad)), 'PYTHONIOENCODING': 'utf-8'}, text=True,
                            encoding='utf-8', stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert result.returncode == 0, result.stdout+'\n'+result.stderr
