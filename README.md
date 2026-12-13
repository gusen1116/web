# web
python test dev  web

아무도 쓰지 마세요
작동 안해요 

## 개발 실행 및 검증

시스템 Python의 사용자 패키지 경로에 `requirements.txt`를 설치한 다음 tmux에서 실행합니다. HTML 정제에
필요한 `bleach[css]`와 코드 강조용 `Pygments`도 포함되어 있습니다.

```bash
python3 -m pip install --user --break-system-packages -r requirements.txt
tmux new-session -d -s web -c /home/gusen/web
tmux send-keys -t web:0.0 'FLASK_CONFIG=development /usr/bin/python3 run.py' Enter
tmux attach -t web
```

개발 서버는 `http://서버IP:4000`으로 접근할 수 있으며 코드 변경 시 재시작됩니다.
브라우저에서 코드를 실행할 수 있는 웹 디버거는 비활성화되어 있습니다.
tmux에서 `Ctrl+B`, `D`를 차례로 누르면 서버를 유지한 채 빠져나옵니다.
`web` 세션이 이미 있으면 `tmux attach -t web`으로 접속합니다. 의존성을 설치한 뒤에는
서버를 `Ctrl+C`로 종료하고 `FLASK_CONFIG=development /usr/bin/python3 /home/gusen/web/run.py`로 다시 실행합니다.

```bash
python3 -m unittest discover -s tests -v
npm test
```

기존 포트 스캔 API는 유지됩니다. 앱 프로세스마다 IP당 분당 4회, 전체 분당 12회,
동시 스캔 2개, 스캔당 작업 스레드 32개로 제한되며 초과 요청에는 `429`와
`Retry-After`가 반환됩니다. 한 요청의 포트 수는 최대 2,000개이고 허용 범위는
1~65535입니다. 여러 프로세스로 운영하면 제한도 프로세스 수만큼 늘어나므로
운영 프록시에서 전체 요청 제한을 함께 설정해야 합니다. 클라이언트 IP는 직접
연결 주소를 사용하며 임의의 `X-Forwarded-For` 헤더를 신뢰하지 않습니다.

공개 사진의 GPS 검사는 Flask 응답 처리에서 수행됩니다. 리버스 프록시가 사진을
직접 제공하는 구성에서는 공개 전에 비공개 반입 폴더의 사진을 처리해야 합니다.
`media-sanitize-existing`은 기존 공개 이미지의 형식과 파일명을 유지하며 정리하고,
`media-process-incoming`은 기존처럼 비공개 원본을 처리해 공개 폴더로 이동합니다.
