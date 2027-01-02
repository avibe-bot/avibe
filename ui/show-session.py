"""A chat in the running Avibe of this rig, for its Show Page. Prints its id."""
import os, sys
os.chdir('/tmp')
sys.path = [p for p in sys.path if p not in ('', '.') and '/work/avibe' not in p]
from core.bots import BotService
from storage import projects_service, workbench_sessions_service as sessions
from storage.db import get_cached_sqlite_engine

with BotService() as bots:
    bots.ensure_main_bot()
with get_cached_sqlite_engine().begin() as conn:
    found = projects_service.list_projects(conn)
    made = sessions.create_session(conn, scope_id=found[0]['scope_id'] if found else None, agent_backend='vibey', agent_name='vibey', title='Line', visibility='foreground')
print(made['id'])
