"""Text recognition shares existing paid-call receipts and keeps original detail."""
import json
import os
import subprocess
import sys

import pytest
from fastapi import HTTPException
from enterprise.providers import image_text
from enterprise.tests.test_canvas_image_recovery_main import ROOT, BOOTSTRAP


@pytest.mark.parametrize('text,code',[
    ('[{"rotate_rect":[166,92,164,47,0],"text":"小糯米"},{"rotate_rect":[487,493,[286,26,0,0,90]}]', 'IMAGE_TEXT_INVALID_JSON'),
    (json.dumps({'coordinate_system':'normalized_1000','lines':[[166,94,51,195,90]]}), 'IMAGE_TEXT_MISSING_TEXT'),
    (json.dumps([{'text':'S','rotate_rect':[488,73,[16],31,90]}]), 'IMAGE_TEXT_INVALID_RESULT'),
    (json.dumps([{'text':'S','rotate_rect':[488,73,16,31,180]}]), 'IMAGE_TEXT_INVALID_RESULT'),
])
def test_received_ocr_failures_are_recognized_without_another_call(text,code):
    assert image_text.result_error(text,'qwen-vl-ocr-2025-11-20')['code']==code


def test_received_ocr_accepts_the_previous_real_rectangle_shape_and_empty_image():
    assert image_text.result_error('```json\n[{"rotate_rect":[224,82,71,383,90],"text":"秋冬新品"}]\n```','qwen-vl-ocr-2025-11-20') is None
    assert image_text.result_error('[]','qwen-vl-ocr-2025-11-20') is None


def test_qwen3_real_text_spotting_boxes_preserve_text_and_coordinate_evidence():
    # Shape and values from the real problem-image reply on 2026-12-02.
    received = [{'bbox_2d': [52, 505, 285, 544], 'text_content': '软滑舒适'},
                {'bbox_2d': [888, 111, 937, 145], 'text_content': 'W'}]
    text = image_text.result_text('```json\n' + json.dumps(received) + '\n```', 'qwen3-vl-plus')
    converted = json.loads(text)
    assert converted['recognition_source']['received_lines'] == received
    assert converted['lines'][0]['text'] == '软滑舒适'
    assert converted['lines'][0]['points'][0] == {'x': 52 * 1000 / 999, 'y': 505 * 1000 / 999}
    assert image_text.result_error(text, 'qwen3-vl-plus') is None
    for box in ([0, 0, 1000, 100], [20, 20, 10, 30], [0, 0, True, 10]):
        invalid = image_text.result_text(json.dumps([{'text_content': 'bad', 'bbox_2d': box}]), 'qwen3-vl-plus')
        assert image_text.result_error(invalid, 'qwen3-vl-plus')['code'] == 'IMAGE_TEXT_INVALID_RESULT'
    broken = '[{"bbox_2d": [1,2,3,4]'
    assert image_text.result_text(broken, 'qwen3-vl-plus') == broken


def test_qwen3_spotting_preserves_original_task_and_does_not_use_native_ocr(tmp_path):
    install=tmp_path/'install';app=install/'releases/fixture'
    (app/'static').mkdir(parents=True);(app/'main.py').write_text('# fixture',encoding='utf-8')
    script=BOOTSTRAP+r'''
from PIL import Image
from io import BytesIO
import base64
provider['chat_models']=['qwen3-vl-plus']
# Even an official Qwen host must retain the documented chat spotting method.
provider['base_url']='https://dashscope.aliyuncs.com/compatible-mode/v1'
image=Image.new('RGB',(790,1162),'white');stream=BytesIO();image.save(stream,format='PNG')
original='data:image/png;base64,'+base64.b64encode(stream.getvalue()).decode()
received=[{'bbox_2d':[52,505,285,544],'text_content':'软滑舒适'}]
def spotting_handler(request):
    calls.append((request.method,request.url.path));body=json.loads(request.content)
    assert len(calls)==1 and request.url.path.endswith('/chat/completions')
    assert body['model']=='qwen3-vl-plus' and body['max_tokens']==2048
    assert body['messages'][0]['content'][0]['image_url']['url']==original
    assert 'bbox_2d' in body['messages'][0]['content'][1]['text'] and 'ocr_options' not in body
    return httpx.Response(200,json={'choices':[{'message':{'content':json.dumps(received)}}]})
main.httpx.AsyncClient=lambda **kw:original_client(transport=httpx.MockTransport(spotting_handler),**kw)
async def check():
    accepted=await main.create_canvas_llm_task(main.CanvasLLMTaskRequest(request_id='8'*32,message='识别文字',model='qwen3-vl-plus',provider='zhenzhen',images=[original],image_text_recognition=True),None)
    await asyncio.gather(*main.CANVAS_TASK_RUNNERS)
    result=await main.get_canvas_llm_task(accepted['task_id'])
    assert result['status']=='succeeded',result
    data=json.loads(result['result']['text'])
    assert data['recognition_source']['received_lines']==received
    assert data['lines'][0]['text']=='软滑舒适'
    again=await main.get_canvas_llm_task(accepted['task_id'])
    assert again['result']==result['result'] and len(calls)==1
asyncio.run(check())
'''
    result=subprocess.run([sys.executable,'-B','-c',script,str(ROOT),str(install),str(tmp_path/'local')],
        cwd=ROOT,env=dict(os.environ,PYTHONDONTWRITEBYTECODE='1',PYTHONUTF8='1'),capture_output=True,text=True,encoding='utf-8',timeout=40)
    assert result.returncode==0,result.stdout+result.stderr


@pytest.mark.parametrize('model,protocol,images,videos,history,system',[
    ('seedream-v5.5','openai',['a'],[],[],''),
    ('qwen-vl-ocr','apimart',['a'],[],[],''),
    ('qwen-vl-ocr','openai',['a','b'],[],[],''),
    ('qwen-vl-ocr','openai',['a'],['v'],[],''),
    ('qwen-vl-ocr','openai',['a'],[],[{'role':'user','content':'old'}],''),
    ('qwen-vl-ocr','openai',['a'],[],[],'extra instructions'),
])
def test_wrong_model_or_extra_media_is_rejected_before_transport(model,protocol,images,videos,history,system):
    with pytest.raises(HTTPException) as error:
        image_text.validate_input(model,{'protocol':protocol},images,videos,history,system)
    assert error.value.status_code==400


def test_original_ocr_task_preserves_image_and_recovers_received_text_without_new_request(tmp_path):
    install=tmp_path/'install';app=install/'releases/fixture'
    (app/'static').mkdir(parents=True);(app/'main.py').write_text('# fixture',encoding='utf-8')
    script=BOOTSTRAP+r'''
from PIL import Image
from io import BytesIO
import base64
provider['chat_models']=['qwen-vl-ocr']
image=Image.new('RGB',(1600,1200),'white');stream=BytesIO();image.save(stream,format='PNG')
original='data:image/png;base64,'+base64.b64encode(stream.getvalue()).decode()
raw_text=json.dumps({'coordinate_system':'normalized_1000','lines':[{'text':'秋冬新品','points':[{'x':10,'y':10},{'x':300,'y':10},{'x':300,'y':80},{'x':10,'y':80}]}]},ensure_ascii=False)
def ocr_handler(request):
    calls.append((request.method,request.url.path));body=json.loads(request.content)
    assert calls==[('POST','/v1/chat/completions')]
    assert body['model']=='qwen-vl-ocr' and body['stream'] is False and body['max_tokens']==4096
    assert len(body['messages'])==1 and body['messages'][0]['role']=='user'
    image_part=body['messages'][0]['content'][0]
    assert image_part['image_url']['url']==original
    prompt=body['messages'][0]['content'][1]['text']
    assert 'ocr_options' not in body and 'normalized_1000' in prompt
    assert 'text' in prompt and 'rotate_rect' in prompt and '不要只返回坐标' in prompt
    assert 'points' not in prompt  # Request Qwen's rotated boxes, not a second coordinate format.
    return httpx.Response(200,json={'choices':[{'message':{'content':raw_text}}]})
main.httpx.AsyncClient=lambda **kw:original_client(transport=httpx.MockTransport(ocr_handler),**kw)
async def check():
    accepted=await main.create_canvas_llm_task(main.CanvasLLMTaskRequest(
        request_id='2'*32,message='识别文字',model='qwen-vl-ocr',provider='zhenzhen',images=[original],image_text_recognition=True),None)
    await asyncio.gather(*main.CANVAS_TASK_RUNNERS)
    result=await main.get_canvas_llm_task(accepted['task_id'])
    assert result['status']=='succeeded' and result['result']['text']==raw_text
    # Reopening consumes the original archived text. Never ask the provider again.
    again=await main.get_canvas_llm_task(accepted['task_id'])
    assert again['result']==result['result'] and len(calls)==1
    assert 'fixture-only-key' not in json.dumps(result)
asyncio.run(check())
'''
    result=subprocess.run([sys.executable,'-B','-c',script,str(ROOT),str(install),str(tmp_path/'local')],
        cwd=ROOT,env=dict(os.environ,PYTHONDONTWRITEBYTECODE='1',PYTHONUTF8='1'),capture_output=True,text=True,encoding='utf-8',timeout=40)
    assert result.returncode==0,result.stdout+result.stderr


def test_image_text_browser_contract():
    subprocess.run(['node',str(ROOT/'enterprise/tests/test_canvas_image_text.js')],cwd=ROOT,check=True,capture_output=True,text=True)
    subprocess.run(['node',str(ROOT/'enterprise/tests/test_canvas_image_text_flow.js')],cwd=ROOT,check=True,capture_output=True,text=True)


def test_marketing_text_entry_is_only_wired_into_smart_canvas():
    assert 'canvas-image-text.js' in (ROOT/'static/smart-canvas.html').read_text(encoding='utf-8')
    assert 'CanvasImageText.install' in (ROOT/'static/js/smart-canvas.js').read_text(encoding='utf-8')
    assert 'canvas-image-text' not in (ROOT/'static/canvas.html').read_text(encoding='utf-8')
    assert 'CanvasImageText' not in (ROOT/'static/js/canvas.js').read_text(encoding='utf-8')
