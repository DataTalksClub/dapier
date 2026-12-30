# The render box. RENDERER is the banner-generator image, pinned by digest.
ARG RENDERER
FROM ${RENDERER}
WORKDIR /box
COPY src/dapier/engine/rpc_socket.py src/dapier/engine/rpc_socket.py
COPY src/dapier/render_box.py src/dapier/render_box.py
# A new named volume takes its owner from here. See the user IDs in compose.yml.
RUN python -c "import os; os.makedirs('/run/render'); os.chown('/run/render', 10006, 10102); os.chmod('/run/render', 0o750)"
ENV PYTHONPATH=/box HOME=/tmp
ENTRYPOINT ["python", "-m", "src.dapier.render_box"]
