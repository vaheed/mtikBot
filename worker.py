#!/usr/bin/env python3
# Separate expiry worker - useful for running as separate process or CronJob.
import os, json, logging, traceback, requests
from datetime import datetime
import psycopg2
import psycopg2.extras

DATABASE_URL = os.getenv('DATABASE_URL')
ROUTERS_JSON = os.getenv('ROUTERS_JSON','[]')
ROUTERS_JSON_FILE = os.getenv('ROUTERS_JSON_FILE')
MIKROTIK_VERIFY = os.getenv('MIKROTIK_VERIFY','true').lower() == 'true'
DISABLE_ON_EXPIRE = os.getenv('DISABLE_ON_EXPIRE','true').lower() == 'true'

def load_routers():
    if ROUTERS_JSON_FILE and os.path.exists(ROUTERS_JSON_FILE):
        try:
            with open(ROUTERS_JSON_FILE,'r',encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            logging.error('Failed to load ROUTERS from file %s: %s', ROUTERS_JSON_FILE, e)
            return []
    try:
        return json.loads(ROUTERS_JSON)
    except Exception as e:
        logging.error('Invalid ROUTERS_JSON; using empty list. Error: %s. Value was: %s', e, ROUTERS_JSON)
        return []

ROUTERS = load_routers()
logger = logging.getLogger('expiry-worker')
logging.basicConfig(level=logging.INFO)

def get_conn():
    return psycopg2.connect(DATABASE_URL, cursor_factory=psycopg2.extras.DictCursor)

def router_by_name(name):
    for r in ROUTERS:
        if r.get('name')==name:
            return r
    return None

def rest_auth(router):
    return (router['user'], router['pass'])

def router_base(router):
    return f"https://{router['ip']}/rest"

def find_ppp_secret(router, username):
    import requests
    url = f"{router_base(router)}/ppp/secret"
    r = requests.get(url, params={'name': username}, auth=rest_auth(router), verify=MIKROTIK_VERIFY, timeout=15)
    r.raise_for_status()
    js = r.json()
    return js[0] if js else None

def patch_ppp_secret(router, id_str, body):
    import requests
    url = f"{router_base(router)}/ppp/secret/{id_str}"
    r = requests.patch(url, json=body, auth=rest_auth(router), verify=MIKROTIK_VERIFY, timeout=15)
    r.raise_for_status()
    return r.json()

def run_once():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT tg_username, router_name FROM accounts WHERE expires_at <= now() AND status!='expired'")
            rows = cur.fetchall()
            for row in rows:
                username = row['tg_username']
                router = router_by_name(row['router_name'])
                if router and DISABLE_ON_EXPIRE:
                    try:
                        secret = find_ppp_secret(router, username)
                        if secret:
                            patch_ppp_secret(router, secret['.id'], {'disabled': 'true'})
                            cur.execute("UPDATE accounts SET status='expired' WHERE tg_username=%s", (username,))
                            conn.commit()
                            logger.info('Disabled expired user %s on %s', username, router['name'])
                    except Exception as e:
                        logger.error('Error disabling %s: %s', username, e)

if __name__ == '__main__':
    run_once()
