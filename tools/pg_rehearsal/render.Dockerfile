# The render box. RENDERER is the banner-generator image, pinned by digest.
ARG RENDERER
FROM ${RENDERER}
WORKDIR /box
COPY src/dapier/engine/rpc_socket.py src/dapier/engine/rpc_socket.py
COPY tools/pg_rehearsal/render_box.py tools/pg_rehearsal/render_box.py
ENV PYTHONPATH=/box HOME=/tmp
ENTRYPOINT ["python", "-m", "tools.pg_rehearsal.render_box"]
