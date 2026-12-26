"""Keep request reservations and settlement, with no monetary admission ceiling."""
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import runpy
import secrets

HERE=Path(__file__).resolve().parent
POLICY=json.loads((HERE/'policy.json').read_bytes())
frozen=runpy.run_path(str(HERE.parent/'m5r2-gateway/gateway.py'))
Route,compact,parse_json=(frozen[k] for k in ('Route','compact','parse_json'))


class Ledger(frozen['Ledger']):
    def __init__(self,cfg):
        if {k:v for k,v in cfg.items() if k!='ledgerPath'}!=POLICY:
            raise ValueError('Unregistered budget or concurrency policy')
        self.path=Path(cfg['ledgerPath'])
        if not self.path.is_absolute():
            raise ValueError('Absolute host ledger required')
        self.path.parent.mkdir(parents=True,exist_ok=True)
        # Only an internal Decimal comparison bound. Persisted budgets are JSON null.
        self.trial=self.batch=self.parent_trial=self.parent_batch=Decimal('Infinity')
        policy_digest=hashlib.sha256(compact(POLICY)).hexdigest()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS budget(id INTEGER PRIMARY KEY CHECK(id=1), binding TEXT)')
            db.execute('INSERT OR IGNORE INTO budget VALUES (1,?)',(policy_digest,))
            if db.execute('SELECT binding FROM budget WHERE id=1').fetchone()!=(policy_digest,):
                raise ValueError('Ledger belongs to another policy')
            db.execute('CREATE TABLE IF NOT EXISTS identity(id INTEGER PRIMARY KEY CHECK(id=1), nonce TEXT)')
            db.execute('INSERT OR IGNORE INTO identity VALUES (1,?)',(secrets.token_hex(32),))
            nonce=db.execute('SELECT nonce FROM identity WHERE id=1').fetchone()[0]
            self.binding=hashlib.sha256((policy_digest+nonce).encode()).hexdigest()
            db.execute('CREATE TABLE IF NOT EXISTS registered(trial TEXT PRIMARY KEY, route TEXT, rubric TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS parent_registered(trial TEXT PRIMARY KEY)')
            db.execute('''CREATE TABLE IF NOT EXISTS parent_calls(ticket TEXT PRIMARY KEY,trial TEXT,state TEXT,
                held TEXT,cost TEXT,diagnostic TEXT)''')
            db.execute('''CREATE TABLE IF NOT EXISTS calls(trial TEXT,ordinal INTEGER,decision TEXT,body TEXT,
                route TEXT,state TEXT,held TEXT,cost TEXT,usage TEXT,diagnostic TEXT,http INTEGER,
                provider_body TEXT,outbound_body TEXT,returned_model TEXT,PRIMARY KEY(trial,ordinal),UNIQUE(trial,decision))''')
            db.execute('CREATE TABLE IF NOT EXISTS critic_audit(audit_ref TEXT PRIMARY KEY,trial TEXT NOT NULL,ordinal INTEGER,metadata TEXT NOT NULL)')


if __name__=='__main__':
    # The fixed-vote arm keeps a role receipt and never calls a Critic provider.
    os.environ.pop('M5_CRITIC_DEEPSEEK_KEY',None)
    critic=frozen['critic']
    critic.Ledger=Ledger
    def reject(self):
        self.answer(403,{'error':'fixed vote; no critic provider'})
    critic.CriticHandler.do_POST=reject
    critic.main()
