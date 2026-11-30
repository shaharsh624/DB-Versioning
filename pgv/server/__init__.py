"""The pgv team server (Phase 5): a hub like GitHub for pgv repositories.

The server reuses pgv's core directly; it is the ONLY writer of its metadata database and object
store (decision 62), so permissions, branch protection and reviews cannot be bypassed.  Needs the
optional extra `pip install pgv[server]` (FastAPI, uvicorn, argon2-cffi).
"""
