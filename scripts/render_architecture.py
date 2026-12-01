"""문서용 아키텍처 PNG 생성. Pillow와 한국어 폰트가 필요하다."""
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
FONT = Path('/System/Library/Fonts/AppleSDGothicNeo.ttc')
if not FONT.exists():
    raise SystemExit('FONT를 설치된 한국어 폰트 경로로 지정하세요.')
canvas = Image.new('RGB', (1760, 1060), '#f7f9fc')
draw = ImageDraw.Draw(canvas)


def text(x, y, value, size=27, color='#334155', bold=False):
    font = ImageFont.truetype(str(FONT), size, index=6 if bold else 3)
    draw.multiline_text((x, y), value, font=font, fill=color, spacing=13)


def box(bounds, fill, stroke, title, body):
    draw.rounded_rectangle(bounds, radius=23, fill=fill, outline=stroke, width=3)
    x, y, _, _ = bounds
    text(x+28, y+25, title, 33, stroke, True)
    text(x+28, y+85, body)


def arrow(points, color='#64748b'):
    draw.line(points, fill=color, width=4, joint='curve')
    x, y = points[-1]
    px, py = points[-2]
    if x != px:
        sign = 1 if x > px else -1
        draw.polygon([(x,y),(x-sign*14,y-8),(x-sign*14,y+8)],fill=color)
    else:
        sign = 1 if y > py else -1
        draw.polygon([(x,y),(x-8,y-sign*14),(x+8,y-sign*14)],fill=color)


text(65, 40, 'PR 머지 예측 API', 52, '#0f172a', True)
text(65, 110, 'Java가 요청·이력을 관리하고, Python이 기존 피처 함수와 R1 모델을 실행한다.', 29)
box((65,330,340,580), '#ffffff','#64748b','클라이언트','Swagger / curl\nPR 정보 JSON 전송\n확률·버전·시간 확인')
box((470,245,1010,690),'#eaf2ff','#2563eb','Java · Spring Boot','입력 검증 · 오류 응답\n① 이전 PR 수 결정\n② 피처 준비 요청\n③ 캐시 조회 → 필요 시 추론\n④ 요청·피처·결과 저장\nDB 커밋 후 응답')
box((1190,195,1690,465),'#ecf9f1','#16834b','Python · FastAPI','build_features()로 피처 17개\nR1 XGBoost 추론\n프로세스 시작 때 모델 1회 로드')
box((1190,570,1690,785),'#fff3e8','#c95b16','Redis · 선택 가능','확률만 저장 / TTL 60초\n키 = 모델 버전 + 피처 해시\n장애 시 BYPASS로 추론')
box((470,835,1010,1020),'#efefff','#6366c3','H2 · 파일 DB','원본 JSON · 피처 17개 · 결과\n서로 다른 PR 이력 / 재시작 후 유지')
arrow([(340,390),(470,390)])
text(352,346,'요청',24)
arrow([(470,535),(340,535)])
text(352,550,'응답',24)
arrow([(1010,295),(1190,295)],'#16834b')
text(1025,253,'prepare · 매번',23)
arrow([(1190,354),(1010,354)],'#16834b')
text(1024,370,'피처·버전·해시',23)
arrow([(1010,440),(1110,440),(1110,435),(1190,435)],'#16834b')
text(1015,470,'infer · MISS/BYPASS',23)
arrow([(1010,610),(1190,610)],'#c95b16')
text(1040,570,'GET / SET',24)
arrow([(1190,665),(1010,665)],'#c95b16')
text(1048,686,'HIT: 확률',24)
arrow([(650,835),(650,690)],'#6366c3')
text(490,747,'① 이력 집계',26,'#6366c3')
arrow([(850,690),(850,835)],'#6366c3')
text(865,747,'④ 저장',26,'#6366c3')
text(1190,845,'외부 응답은 기존 3개 필드 유지',28,'#0f172a',True)
text(1190,895,'merge_probability\nmodel_version · elapsed_ms',27)
text(1190,1000,'HIT도 prepare는 호출한다. HTTP 시간은 별도 측정.',22)
target=ROOT/'code/backend/docs/architecture.png'
canvas.save(target)
print(target)
