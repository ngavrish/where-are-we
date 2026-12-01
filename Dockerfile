FROM python:3.12-alpine
RUN apk add --no-cache git
COPY . /src
RUN pip install --no-cache-dir /src && rm -rf /src
WORKDIR /work
ENTRYPOINT ["where-are-we"]
CMD ["--repo", "/work", "--out", "/out"]
