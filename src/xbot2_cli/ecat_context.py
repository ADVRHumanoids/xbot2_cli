#todo(@alaurenzi) generate python code from proto if needed

from xbot2_cli.ecat.api import read_sdo, write_sdo, set_uri, reply_cmd, set_timeout
from xbot2_cli.ecat.base_io import master_cmd_get_slave_descr, flash_cmd_save_flash
from xbot2_cli.ecat.base_cmd import SdoInfo
from xbot2_cli.ecat import synapticon as syn
from xbot2_cli.utils import print_table, as_list, fetch_from_cache, write_to_cache

from dataclasses import dataclass, field
import os
import yaml
from typing import List, Dict

@dataclass
class Arguments:
    uri: str = ''
    id: int = -1
    name: List[str] = field(default_factory=list)
    value: str = ''
    cmd: str = ''
    action: str = ''
    method: int = None
    torque_pct: int = None
    skip_phase_order: bool = False
    timeout: float = 30.0
    save: bool = False
    yes: bool = False

class Context:

    def __init__(self, cli=True, uri=None):

        # cmds
        self.cmd_dict = {
            'CIRCULO_SAVE_PARAMS': ('Save_Params', 1702257011), 
            'ADVRF_POWER_MOTORS_ON': ('ctrl_status_cmd', 72), 
            'ADVRF_POWER_MOTORS_OFF': ('ctrl_status_cmd', 132),
        }

        # set uri from persistent config
        if uri is None:
            uri = self.get_config('uri', 'localhost:5555')
            self.set_uri(Arguments(uri=uri))
        else:
            self.set_uri(Arguments(uri=uri))

        # fetch sdo list from cache
        self.cache_file = os.path.expanduser('~/.config/xbot2_cli/cache_ecat.yaml')
        cache_dict = fetch_from_cache(self.cache_file, ['sdo_list', 'sdo_dict'])
        if cache_dict is not None:
            self.sdo_list = cache_dict['sdo_list']
            self.sdo_dict = cache_dict['sdo_dict']
        else:
            self.sdo_list = None 
            self.sdo_dict = None


    def update_cache(self):
        self.sdo_list = set()
        self.sdo_dict = dict()
        for id in self.list_id(Arguments(), verbose=False):
            if id < 0:
                continue
            print(id)
            sdo = self.list_sdo(Arguments(id=id), verbose=False)
            self.sdo_dict[id] = sdo
            self.sdo_list.update(sdo)
        write_to_cache(self.cache_file, {'sdo_list': list(self.sdo_list), 'sdo_dict': self.sdo_dict})

    def set_config_or_print(self, args: Arguments, verbose=True):
        if args.value is None:
            config = self.get_config(args.name)
            if verbose:
                print(config)
            return config
        self.set_config({args.name: args.value})

    def set_config(self, config_dict):
        config_dir = os.path.expanduser('~/.config/xbot2_cli')
        config_file = os.path.join(config_dir, 'config.yaml')
        if os.path.exists(config_file):
            with open(config_file, 'r') as file:
                existing_config = yaml.safe_load(file)
                existing_config.update(config_dict)
                config_dict = existing_config
        os.makedirs(config_dir, exist_ok=True)
        
        with open(config_file, 'w') as file:
            yaml.dump(config_dict, file)
    
    def get_config(self, key, default=None):
        config_dir = os.path.expanduser('~/.config/xbot2_cli')
        config_file = os.path.join(config_dir, 'config.yaml')
        if not os.path.exists(config_file):
            return default
        with open(config_file, 'r') as file:
            config = yaml.safe_load(file)
            return config.get(key, default)

    def set_uri(self, args: Arguments, verbose=True):
        set_uri(args.uri)

    def list_id(self, args: Arguments, verbose=True):
        try:
            res = reply_cmd(master_cmd_get_slave_descr)
        except KeyError:
            verbose and print('Failed to list IDs')
            return []
        ids = [int(v['robot_id']) for v in res.values()]
        verbose and print(ids)
        return ids

    def get_slave_description(self, args: Arguments, verbose=True):
        try:
            res = reply_cmd(master_cmd_get_slave_descr)
        except KeyError:
            verbose and print('Failed to get slave description')
            return {}
        if verbose:
            names = sorted({k for v in res.values() for k in v.keys()})
            rows = [['id/pos'] + names]
            for id, descr in res.items():
                rows.append([id] + [descr.get(n, '') for n in names])
            print_table(rows)
        return res
    
    def list_sdo(self, args: Arguments, verbose=True):
        res = reply_cmd(SdoInfo(u'SDO_NAME').set_bid(args.id))
        if not isinstance(res, list):
            raise RuntimeError('Failed to list SDOs')
        if verbose:
            print('\n'.join(res))
        return res

    def read_sdo(self, args: Arguments, verbose=True):
        # check args.id is a list of integers
        id = as_list(args.id, check_none=False)
        if len(id) == 0:
            id = self.list_id(args, verbose=False)
        name = as_list(args.name)
        res = read_sdo(name, id)
        rows = [['ID'] + name]
        if verbose:
            for id, sdos in res.items():
                if not isinstance(sdos, dict):
                    continue
                row = [id]
                for n in name:
                    row.append(sdos[n])
                rows.append(row)
            print_table(rows)
        return res
    
    def write_sdo(self, args: Arguments, verbose=True):
        id = as_list(args.id, check_none=False)
        if len(id) == 0:
            id = self.list_id(args, verbose=False)
        name = as_list(args.name)
        value = as_list(args.value)
        res = write_sdo(dict(zip(name, value)), id)
        self.read_sdo(args, verbose=verbose)
    
    def exec_cmd(self, args: Arguments, verbose=True):
        sdo_name, sdo_value = self.cmd_dict[args.cmd]
        self.write_sdo(args=Arguments(id=args.id, value=sdo_value, name=sdo_name), verbose=True)

    def synapticon_ids(self):
        """IDs of slaves exposing the commutation offset object."""
        ids = []
        for id in self.list_id(Arguments(), verbose=False):
            if id < 0:
                continue
            if self.sdo_dict is not None and id in self.sdo_dict:
                sdo = self.sdo_dict[id]
            else:
                sdo = self.list_sdo(Arguments(id=id), verbose=False)
            if syn.OFFSET in sdo:
                ids.append(id)
        return ids

    def synapticon_offset_angle(self, args: Arguments, verbose=True):
        ids = as_list(args.id, check_none=False)
        try:
            if args.action == 'read':
                return self._offset_read(ids or self.synapticon_ids(), verbose)
            if not ids:
                raise syn.SynapticonError(f'{args.action} requires explicit --id')
            if args.action == 'write':
                return self._offset_write(ids, args, verbose)
            if args.action == 'calibrate':
                return self._offset_calibrate(ids, args, verbose)
        except syn.SynapticonError as e:
            print(f'error: {e}')
            raise SystemExit(1)

    def _offset_read(self, ids, verbose=True):
        res = {}
        rows = [['ID', 'offset', 'el. deg', 'state', 'method', 'torque %']]
        for id in ids:
            info = syn.SynapticonDrive(id, verbose=verbose).read_offset_info()
            res[id] = info
            offset = int(info[syn.OFFSET])
            state = int(info[syn.OFFSET_STATE])
            rows.append([id, offset, f'{syn.offset_to_deg(offset):.1f}',
                         syn.OFFSET_STATE_NAMES.get(state, state),
                         info[syn.METHOD], info[syn.TORQUE_PCT]])
        if verbose:
            print_table(rows)
        return res

    def _offset_write(self, ids, args, verbose=True):
        if args.value is None:
            raise syn.SynapticonError('write requires a value')
        value = int(args.value, 0)
        if verbose:
            print('WARNING: a wrong commutation offset can make the motor run away or overcurrent')
        if not args.yes and not self._confirm(f'write offset {value} to ids {ids}?'):
            return
        for id in ids:
            drive = syn.SynapticonDrive(id, verbose=verbose)
            drive.write_offset(value)
            if args.save:
                drive.save_params()
        return self._offset_read(ids, verbose)

    def _offset_calibrate(self, ids, args, verbose=True):
        if args.value is not None:
            raise syn.SynapticonError('calibrate takes no value')
        print('Commutation offset detection:\n'
              ' - the ecat master must run in config_mode (no PDO exchange)\n'
              ' - the motor will be powered and MAY ROTATE (up to one pole pair with method 0)\n'
              ' - the joint must be unloaded and free to move; release the brake if needed')
        if not args.yes and not self._confirm(f'calibrate ids {ids}?'):
            return
        results = {}
        for id in ids:
            drive = syn.SynapticonDrive(id, verbose=verbose)
            results[id] = drive.calibrate(method=args.method,
                                          torque_pct=args.torque_pct,
                                          phase_order=not args.skip_phase_order,
                                          timeout=args.timeout)
            if args.save:
                drive.save_params()
        if verbose:
            rows = [['ID', 'old offset', 'new offset', 'new el. deg']]
            for id, (old, new) in results.items():
                rows.append([id, old, new, f'{syn.offset_to_deg(new):.1f}'])
            print_table(rows)
            if not args.save:
                print('offsets are NOT saved to flash (use --save, or `ecat cmd CIRCULO_SAVE_PARAMS`)')
        return results

    @staticmethod
    def _confirm(question):
        try:
            return input(f'{question} [y/N] ').strip().lower() in ('y', 'yes')
        except EOFError:
            return False
    

# set_uri('kyon-mio-5375:5555')

# res = reply_cmd(master_cmd_get_slave_descr)
# print(res)

# ids = [v['robot_id'] for v in res.values()]
# print(ids)


# res = read_sdo(['Assigned_name'], ids[1:])
# print(res)

# res = reply_cmd(SdoInfo(u'SDO_NAME').set_bid(61))
# print(res)

# res = reply_cmd(SdoInfo(u'SDO_OBJD').set_bid(61))
# print(res)
