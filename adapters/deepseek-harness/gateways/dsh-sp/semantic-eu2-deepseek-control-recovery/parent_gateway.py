"""Native DeepSeek gateway for the bounded control-protocol recovery runtime."""
import argparse
from contextlib import contextmanager
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import sys
import urllib.request

HERE = Path(__file__).resolve().parent
FROZEN = HERE.parent / 'semantic-eu2-menu-recovery-deepseek'
RESOURCES = HERE.parent / 'resources-10'
HTTP_SLOTS = 30
MODEL = 'deepseek-v4-pro'


def load(name, path):
    spec = spec_from_file_location(name, path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def install_pool(study):
    sys.path.insert(0,str(RESOURCES))
    resources=load('frozen_native_parent_meter',RESOURCES/'parent_gateway.py')
    import shared_slots
    shared_slots.POLICY={**shared_slots.POLICY,'globalHttp':HTTP_SLOTS,'perTrialHttp':HTTP_SLOTS}
    resources.HOST_POOL=study/'private/http-slots'
    return resources


@contextmanager
def configured(args,key,*,open_upstream=None):
    directory=Path(args.root).resolve()
    study=directory.parents[1]
    resources=install_pool(study)
    meter=resources.base
    menu=load('native_deepseek_menu_boundary',HERE/'messages_menu.py')
    close=load('frozen_public_close_parser',HERE.parent/'consumer-verification/close_wire.py')
    meter.old.select_transport(False)
    config=json.loads(Path(args.config).read_bytes())
    with resources.ParentGateway(config,args.trial,args.root,key) as server:
        stopped=study/'PROVIDER-STOP'
        notice=load('native_deepseek_control_view',FROZEN/'phase_notice.py')
        boundary=notice.bind(menu.MenuBoundary(directory,stopped,close.terminal_receipt))
        normal=urllib.request.urlopen
        original=open_upstream or normal

        def open_(request,*positional,**named):
            return boundary.open(original,request,*positional,**named)

        class Handler(resources.Handler):
            def do_POST(self):
                if stopped.exists():
                    self.answer(503,{'error':'shared-provider-admission-closed'})
                    return
                return super().do_POST()

            def forward_with_slot(self,trial,payload,slot):
                token=menu.CURRENT.set(slot)
                try:
                    return super().forward_with_slot(trial,payload,slot)
                finally:
                    menu.CURRENT.reset(token)

        server.RequestHandlerClass=Handler
        urllib.request.urlopen=open_
        try:
            route=meter.Route(config['route'])
            identity=dict(model=route.model,mode=route.mode,protocol=route.protocol,
                          routeSha256=route.identity,systemSha256=config['systemSha256'])
            yield server,identity
        finally:
            urllib.request.urlopen=normal
            server.close_cell(args.trial)


def main():
    parser=argparse.ArgumentParser()
    for key in ('config','trial','task','arm','root','receipt'):
        parser.add_argument('--'+key,required=True)
    args=parser.parse_args()
    key=os.environ['M5_PARENT_DEEPSEEK_KEY']
    with configured(args,key) as (server,identity):
        receipt=dict(url=server.url,trial=args.trial,task=args.task,arm=args.arm,criticIdentity=identity,
                     model=MODEL,mode='deepseek-disabled',budgetBinding=server.shared.binding,protocol='anthropic-messages')
        fd=os.open(args.receipt,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'w',encoding='utf8') as f:
            json.dump(receipt,f)
            f.flush()
            os.fsync(f.fileno())
        server.serve_forever()


if __name__=='__main__':
    main()
