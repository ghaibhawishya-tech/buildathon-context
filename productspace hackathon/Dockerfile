FROM node:22-bookworm-slim AS youtube-runtime
FROM python:3.12-slim-bookworm
COPY --from=youtube-runtime /usr/local/bin/node /usr/local/bin/node
RUN apt-get update && apt-get install -y --no-install-recommends curl libatomic1 libstdc++6 fonts-dejavu-core fonts-noto-core && rm -rf /var/lib/apt/lists/*
WORKDIR /studio
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py automation.py youtube_upload.py live_capture.py framing.py chat.py kinetic.py narration.py sources.py editor.py speech.py media.py engine.py demo.json brief.json README.md AFTERTONE-AUTOMATION.md .env.example Dockerfile .dockerignore compose.yaml Caddyfile ./
COPY motion ./motion
COPY static ./static
RUN python motion/film.py exports/cinematic_video.mp4 && python motion/film.py --portrait exports/aftertone_short.mp4 && python motion/studio_cut.py
RUN useradd --system --uid 10001 --create-home aftertone && install -d -o aftertone -g aftertone -m 0700 /studio/data
USER aftertone
ENV HOST=0.0.0.0 PORT=8787 AFTERTONE_DATA=/studio/data
EXPOSE 8787
CMD ["sh","-c","umask 077 && exec python app.py"]
