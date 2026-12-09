# Third-party notices

kartā copies no third-party source into this repository. Exact resolved
versions are in `uv.lock`.

| Dependency | Licence |
|---|---|
| FastAPI, Pydantic | MIT |
| uvicorn, httpx | BSD-3-Clause |

Container base images: `python:3.12.12-slim` and `ghcr.io/astral-sh/uv:0.10.7`.

[Marg](https://github.com/claritypath-us/marg) (Apache-2.0) is an optional,
separately installed gateway reached over HTTP; none of its code is included.
