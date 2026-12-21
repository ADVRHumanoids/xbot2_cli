"""Synapticon (SOMANET Circulo) commutation angle offset helpers.

References (Synapticon docs, sw5.6):
  - motion_control/advanced_control_options/os_command.html  (0x1023 / 0x1024)
  - actuator_config/commutation_offset_detection.html        (0x2009, procedure)
  - objects_html/2xxx/2001.html                              (0x2001 offset, 0..4095 = 0..360 el. deg)

The procedure requires the ecat master to run in config_mode (bus in PREOP,
no PDO exchange), so that controlword / opmode written via SDO are not
overwritten by the cyclic loop.

The OS command objects 0x1023:1 (Command) and 0x1023:3 (Response) are 8-byte
arrays; the ecat master must declare them as ECT_UNSIGNED64 so that they are
exchanged as decimal little-endian integers.
"""

import time

from .api import reply_cmd
from .base_cmd import SdoCmd

# object names, as exposed by the ecat master (see synapticon_esc.cpp)
OFFSET = 'Commutation_angle_offset'            # 0x2001
OFFSET_STATE = 'State_2'                       # 0x2009:1
TORQUE_PCT = 'Applied_percent_of_rated_torque' # 0x2009:2
METHOD = 'Measurement_method'                  # 0x2009:3
CONTROLWORD = 'Controlword_x6040'
STATUSWORD = 'Statusword_x6041'
OPMODE = 'Modes_of_operation_x6060'
OPMODE_DISPLAY = 'Modes_of_operation_display_x6061'
OS_COMMAND = 'Command'                         # 0x1023:1
OS_RESPONSE = 'Response'                       # 0x1023:3
OS_COMMAND_MODE = 'OS_command_mode'            # 0x1024 (write only)
SAVE_PARAMS = 'Save_Params'                    # 0x1010:1
SAVE_PARAMS_VALUE = 0x65766173                 # 'save' backwards

OFFSET_MAX = 4095
OPMODE_DIAGNOSTICS = -2
OS_CMD_PHASE_ORDER = 4
OS_CMD_OFFSET_DETECTION = 5
OS_CMD_MODE_ABORT = 3

OFFSET_STATE_NAMES = {0: 'INVALID', 1: 'IN_PROGRESS', 2: 'VALID'}
OFFSET_STATE_VALID = 2

OS_ERRORS = {
    251: 'command not allowed',
    252: 'command aborted',
    253: 'command timeout',
    254: 'unsupported command',
}

CW_SHUTDOWN = 0x06
CW_SWITCH_ON = 0x07
CW_ENABLE_OP = 0x0F
CW_FAULT_RESET = 0x80


class SynapticonError(RuntimeError):
    pass


def offset_to_deg(offset):
    return offset * 360.0 / (OFFSET_MAX + 1)


def cia402_state(sw: int) -> str:
    if sw & 0x4F == 0x00:
        return 'NOT_READY_TO_SWITCH_ON'
    if sw & 0x4F == 0x40:
        return 'SWITCH_ON_DISABLED'
    if sw & 0x6F == 0x21:
        return 'READY_TO_SWITCH_ON'
    if sw & 0x6F == 0x23:
        return 'SWITCHED_ON'
    if sw & 0x6F == 0x27:
        return 'OPERATION_ENABLED'
    if sw & 0x6F == 0x07:
        return 'QUICK_STOP_ACTIVE'
    if sw & 0x4F == 0x0F:
        return 'FAULT_REACTION_ACTIVE'
    if sw & 0x4F == 0x08:
        return 'FAULT'
    return 'UNKNOWN'


def decode_os_response(resp: int):
    """Split a 0x1023:3 value (little-endian uint64) into (status, payload bytes 2..7)."""
    status = resp & 0xFF
    payload = (resp >> 16) & 0xFFFFFFFFFFFF
    return status, payload


def os_status_str(status: int) -> str:
    if status == 0:
        return 'done'
    if status == 1:
        return 'done (reply)'
    if status == 2:
        return 'error'
    if status == 3:
        return 'error (reply)'
    if 100 <= status <= 200:
        return f'running {status - 100}%'
    if status == 255:
        return 'running'
    return f'unknown ({status})'


class SynapticonDrive:

    def __init__(self, id: int, verbose=True):
        self.id = id
        self.verbose = verbose

    def log(self, *args):
        if self.verbose:
            print(f'[{self.id}]', *args)

    # low level sdo access

    def sdo(self, rd=(), wr=None):
        """Write `wr` (in order), then read `rd`, in a single request."""
        wr = wr or {}
        res = reply_cmd(SdoCmd(rd_sdo=list(rd), wr_sdo=wr).set_bid(self.id))
        if rd and not isinstance(res, dict):
            raise SynapticonError(f'id {self.id}: bad SDO reply {res!r}')
        try:
            return {n: res[n] for n in rd}
        except KeyError as e:
            raise SynapticonError(f'id {self.id}: SDO {e} missing in reply {res!r}')

    def read(self, *names):
        return self.sdo(rd=names)

    def read1(self, name):
        return self.read(name)[name]

    def write(self, name, value, check=True):
        """Write and (optionally) read back."""
        res = self.sdo(rd=[name] if check else [], wr={name: value})
        if check and int(res[name]) != int(value):
            raise SynapticonError(f'id {self.id}: wrote {name}={value}, read back {res[name]}')

    # offset

    def read_offset_info(self):
        return self.read(OFFSET, OFFSET_STATE, METHOD, TORQUE_PCT)

    def write_offset(self, value: int):
        if not 0 <= value <= OFFSET_MAX:
            raise SynapticonError(f'offset must be in [0, {OFFSET_MAX}], got {value}')
        self.write(OFFSET, value)

    def save_params(self):
        self.log('saving parameters to flash')
        self.sdo(wr={SAVE_PARAMS: SAVE_PARAMS_VALUE})

    # cia402

    def statusword(self):
        return int(self.read1(STATUSWORD))

    def wait_state(self, target, timeout=2.0):
        t0 = time.monotonic()
        while True:
            sw = self.statusword()
            state = cia402_state(sw)
            if state == target:
                return sw
            if state == 'FAULT' or time.monotonic() - t0 > timeout:
                raise SynapticonError(
                    f'id {self.id}: expected {target}, got {state} (statusword 0x{sw:04X}); '
                    'is the ecat master running in config_mode?')
            time.sleep(0.05)

    def controlword(self, cw):
        self.sdo(wr={CONTROLWORD: cw})

    def set_opmode(self, opmode, timeout=2.0):
        self.sdo(wr={OPMODE: opmode})
        t0 = time.monotonic()
        while int(self.read1(OPMODE_DISPLAY)) != opmode:
            if time.monotonic() - t0 > timeout:
                raise SynapticonError(f'id {self.id}: opmode {opmode} not accepted')
            time.sleep(0.05)

    def enable(self):
        sw = self.statusword()
        state = cia402_state(sw)
        self.log(f'drive state {state} (0x{sw:04X})')
        if state == 'OPERATION_ENABLED':
            raise SynapticonError(f'id {self.id}: drive already enabled, refusing to continue')
        if state in ('FAULT', 'FAULT_REACTION_ACTIVE'):
            self.log('fault reset')
            self.controlword(0)
            self.controlword(CW_FAULT_RESET)
            self.wait_state('SWITCH_ON_DISABLED')
        self.controlword(CW_SHUTDOWN)
        self.wait_state('READY_TO_SWITCH_ON')
        self.controlword(CW_SWITCH_ON)
        self.wait_state('SWITCHED_ON')
        self.controlword(CW_ENABLE_OP)
        self.wait_state('OPERATION_ENABLED')
        self.log('operation enabled')

    def disable(self):
        self.controlword(CW_SHUTDOWN)

    # os commands

    def os_command(self, cmd: int, timeout: float):
        """Run an OS command, poll for completion, return (status, payload)."""
        self.log(f'os command {cmd}')
        # a pending, unread response would make the drive ignore the command
        # and raise OsCmdCol: read it first
        self.read1(OS_RESPONSE)
        # writing subindex 1 executes the command
        self.sdo(wr={OS_COMMAND: cmd})
        t0 = time.monotonic()
        last = None
        while True:
            # reading subindex 3 also re-arms the command interface
            resp = int(self.read1(OS_RESPONSE))
            status, payload = decode_os_response(resp)
            if status != last:
                self.log(f'  status: {os_status_str(status)}')
                last = status
            if status <= 3:
                return status, payload
            if time.monotonic() - t0 > timeout:
                self.os_abort()
                raise SynapticonError(f'id {self.id}: os command {cmd} timed out after {timeout} s')
            time.sleep(0.1)

    def os_abort(self):
        self.log('aborting os command')
        self.sdo(wr={OS_COMMAND_MODE: OS_CMD_MODE_ABORT})
        time.sleep(0.1)
        try:
            self.read1(OS_RESPONSE)  # read response to re-arm
        finally:
            # back to 'execute immediately', otherwise next commands are discarded
            self.sdo(wr={OS_COMMAND_MODE: 0})

    def check_os_result(self, cmd, status, payload):
        if status in (2, 3):
            err = payload & 0xFF if status == 3 else None
            msg = OS_ERRORS.get(err, f'code {err}') if err is not None else 'no details'
            raise SynapticonError(f'id {self.id}: os command {cmd} failed: {msg}')

    # calibration

    def calibrate(self, method=None, torque_pct=None, phase_order=True, timeout=30.0):
        """Run commutation offset detection. Returns (old_offset, new_offset)."""
        info = self.read_offset_info()
        old_offset = int(info[OFFSET])
        old_opmode = int(self.read1(OPMODE_DISPLAY))
        self.log(f'current offset {old_offset} ({offset_to_deg(old_offset):.1f} deg), '
                 f'state {OFFSET_STATE_NAMES.get(int(info[OFFSET_STATE]), info[OFFSET_STATE])}, '
                 f'opmode {old_opmode}')

        if method is not None:
            self.write(METHOD, method)
        if torque_pct is not None:
            if not 0 <= torque_pct <= 100:
                raise SynapticonError(f'torque percent must be in [0, 100], got {torque_pct}')
            self.write(TORQUE_PCT, torque_pct)
        info = self.read(METHOD, TORQUE_PCT)
        self.log(f'method {info[METHOD]}, torque {info[TORQUE_PCT]}% of rated')

        try:
            self.set_opmode(OPMODE_DIAGNOSTICS)
            self.enable()

            if phase_order:
                status, payload = self.os_command(OS_CMD_PHASE_ORDER, timeout)
                self.check_os_result(OS_CMD_PHASE_ORDER, status, payload)
                order = 'inverted' if payload & 0xFF else 'normal'
                self.log(f'phase order: {order}')

            status, payload = self.os_command(OS_CMD_OFFSET_DETECTION, timeout)
            self.check_os_result(OS_CMD_OFFSET_DETECTION, status, payload)
            resp_offset = payload & 0xFFFF

        finally:
            # always leave the drive disabled, in its previous opmode
            try:
                self.disable()
            finally:
                self.sdo(wr={OPMODE: old_opmode})

        info = self.read(OFFSET, OFFSET_STATE)
        new_offset = int(info[OFFSET])
        state = int(info[OFFSET_STATE])
        if resp_offset != new_offset:
            self.log(f'WARNING: offset in os response ({resp_offset}) differs from 0x2001 ({new_offset})')
        if state != OFFSET_STATE_VALID:
            raise SynapticonError(f'id {self.id}: offset state is {OFFSET_STATE_NAMES.get(state, state)} after detection')
        self.log(f'new offset {new_offset} ({offset_to_deg(new_offset):.1f} deg), was {old_offset}')
        return old_offset, new_offset
