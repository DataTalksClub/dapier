# The render box. RENDERER is the banner-generator image, pinned by digest.
ARG RENDERER
FROM ${RENDERER}
WORKDIR /box
COPY src/dapier/engine/rpc_socket.py src/dapier/engine/rpc_socket.py
COPY src/dapier/render_box.py src/dapier/render_box.py
ENV PYTHONPATH=/box HOME=/tmp
ENTRYPOINT ["python", "-m", "src.dapier.render_box"]
