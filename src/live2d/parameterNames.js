const labels = {
  '红温':'얼굴 붉어짐', '脸颊泛红':'볼 홍조', '脸颊':'볼', '痛苦':'고통', '眼泪':'눈물',
  '摇动前发':'앞머리 흔들림', '摇动侧发':'옆머리 흔들림', '摇动后发':'뒷머리 흔들림',
  '指示器':'표시기', '叉叉':'가위표',
  '生气':'화남', '开心':'기쁨', '伤心':'슬픔', '担心':'걱정', '尴尬':'난처함',
  '哭泣':'눈물', '战损':'부상', '认真':'진지함', '惊讶':'놀람', '思考':'생각',
  '幸福':'행복', '害羞':'부끄러움', 'Shy害羞':'부끄러움', 'Happy幸福':'행복',
  '愤怒':'분노', '微笑':'미소', '温和':'온화함', '失落':'실망', '不甘':'분함',
  '脸红':'홍조', '脸黑':'얼굴 그늘', '讥笑':'비웃음', '呼吸':'호흡',
  '嘴变':'입 모양', '嘴变2':'입 모양 2', '开心脸红':'기쁨 · 홍조',
  '不甘脸红':'분함 · 홍조', '失落脸黑':'실망 · 그늘', '愤怒脸黑':'분노 · 그늘',
  '害羞脸红':'부끄러움 · 홍조'
};
const parts = {
  '眉毛':'눈썹', '目':'눈', '瞳孔':'동공', '内眼角':'눈 앞머리', '外眼角':'눈꼬리',
  '下眼脸':'아래 눈꺼풀', '上眼脸':'위 눈꺼풀', '身体旋转':'몸 회전', '角度':'각도',
  '眉':'눈썹', '眼':'눈', '眼睛':'눈', '眼珠':'눈동자', '眼球':'눈동자', '眼眶':'눈가',
  '上眼皮':'위 눈꺼풀', '下眼皮':'아래 눈꺼풀', '上眼睑':'위 눈꺼풀', '下眼睑':'아래 눈꺼풀',
  '眼高光':'눈 하이라이트', '嘴':'입', '嘴巴':'입', '嘴部':'입', '头部':'머리', '身体':'몸'
};
const axes = {
  '前形变':'안쪽 모양', '后形变':'바깥쪽 모양', '形变':'모양',
  '开闭':'열림', '张开和闭合':'열림', '左右':'좌우', '上下':'상하', '微笑':'미소',
  '变形':'모양', '変形':'모양', '角度':'각도', '眉头变形':'안쪽 모양', '眉尾变形':'바깥쪽 모양',
  '眉中变形':'중앙 모양', '长短':'너비', '缩放':'크기', '大小':'크기', 'X':'X', 'Y':'Y', 'Z':'Z'
};
const defaults = {
  ParamAngleX:'머리 좌우', ParamAngleY:'머리 상하', ParamAngleZ:'머리 기울기',
  ParamEyeLOpen:'왼쪽 눈 열림', ParamEyeROpen:'오른쪽 눈 열림',
  ParamMouthOpenY:'입 열림', ParamMouthForm:'입 모양', ParamBreath:'호흡'
};

export function parameterName(id, name) {
  const raw = name?.trim();
  if (!raw || raw === id) return defaults[id] || id;
  const key = raw.replace(/\s/g, '');
  if (labels[key]) return labels[key];
  const number = key.match(/\d+$/)?.[0] || '';
  const base = key.slice(0, key.length - number.length);
  const side = {左:'왼쪽 ',右:'오른쪽 ',L:'왼쪽 ',R:'오른쪽 '}[key[0]] || '';
  const body = side ? base.slice(1) : base;
  for (const [part, label] of Object.entries(parts)) {
    if (!body.startsWith(part)) continue;
    const axis = body.slice(part.length);
    if (!axis || axes[axis]) return side + label + (axis ? ' ' + axes[axis] : '') + (number ? ' ' + number : '');
  }
  return raw;
}
