(function(){
    const words={entry:['编辑文字','Edit image text'],close:['关闭','Close'],recognitionHint:['先识别图片中的文字，再逐行修改或清空。原图会保留；识别和生成分别调用模型，可能计费。','Recognize text, then edit or clear each line. The source is retained. Recognition and generation may incur separate charges.'],
        recognitionModel:['文字识别模型','Text recognition model'],imageModel:['图片编辑模型','Image editing model'],selectModel:['请选择模型','Choose a model'],recognize:['识别文字','Recognize text'],recognizing:['正在识别…','Recognizing…'],queryOriginal:['查询原识别任务','Read original recognition task'],
        noOcrModel:['请先在 API 设置中添加 qwen3-vl-plus 或 Qwen OCR 文字识别模型。','Add qwen3-vl-plus or a Qwen OCR model in API settings.'],noImageModel:['请选择支持当前尺寸的图片编辑模型','Select an image editing model supporting this size'],
        invalidRecognition:['识别结果缺少有效的逐行文字或位置，请在生成任务中核对原结果；本次不会重新调用。','Recognition did not return valid lines and positions. Check the original task; it will not be resubmitted.'],
        missingText:['模型没有返回文字内容，无法继续编辑。原识别任务已保留，查询不会重新调用模型。','The model did not return the text content, so editing cannot continue. The original task is retained; reading it will not call the model again.'],
        invalidData:['文字识别失败：模型返回的数据格式损坏，无法用于编辑。原结果已保留，不会自动重试。','Text recognition failed: the returned data is malformed and cannot be used for editing. The original response is retained; no automatic retry.'],
        viewFailure:['查看失败详情','View failure details'],retry:['重新识别','Recognize again'],
        retryWarning:['重新识别会新建任务，可能再次计费。原失败记录会保留，是否继续？','This creates a new recognition task and may incur another charge. The failed task will be retained. Continue?'],
        confirmRetry:['确认新建识别任务','Confirm new recognition task'],cancelRetry:['取消','Cancel'],
        empty:['未识别到可定位的文字。','No text with a valid position was recognized.'],line:['文字','Text'],reset:['重置文字','Reset text'],remove:['删除文字','Remove text'],settings:['模型与调用来源','Models and source'],
        adaptedSize:['输出 {output}；原图 {source}，按原比例适配模型范围，原素材保留。','Output {output}; source {source}. Adjusted to the model range with the original proportions; the source is retained.'],
        generate:['生成','Generate'],working:['提交中…','Submitting…'],unchanged:['请先修改至少一行文字','Change at least one line first'],loadFailed:['无法读取模型设置','Could not load model settings'],imageUnavailable:['无法读取原图尺寸，请确认原素材仍可打开','Could not read the original image dimensions. Check that the original is still available.'],notAuthorized:['当前账号未获该平台调用授权，请联系管理员。','This account has no access to this provider. Contact your administrator.']};
    window.StudioI18n.register(Object.fromEntries(Object.entries(words).map(([key,[zh,en]])=>['imageText.'+key,{zh,en}])));
})();
