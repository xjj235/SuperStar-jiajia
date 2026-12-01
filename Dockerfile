FROM python:3.13-slim

WORKDIR /app

COPY . /app

# 优先用国内镜像源，失败自动回退到官方源（国外构建也能装）
RUN pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple || pip install -r requirements.txt

# 创建配置文件目录并提供默认配置
RUN mkdir -p /config && \
    cp config_template.ini /config/config.ini

# 定义卷，用户可以挂载自己的配置文件
VOLUME /config

# 使用配置文件启动应用
ENTRYPOINT ["python3", "main.py", "-c", "/config/config.ini"]
