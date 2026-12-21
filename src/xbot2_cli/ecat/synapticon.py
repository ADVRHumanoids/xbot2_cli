"""Synapticon (SOMANET Circulo) commutation angle offset helpers.

References (Synapticon docs, sw5.6):
  - motion_control/advanced_control_options/os_command.html  (0x1023 / 0x1024)
  - actuator_config/commutation_offset_detection.html        (0x2009, procedure)
  - objects_html/2xxx/2001.html                              (0x2001 offset, 0..4095 = 0..360 el. deg)

Controlword / opmode are written via SDO. In run_mode the ecat master copies
them into the rx pdo and stops its CiA402 FSM from driving the Controlword
(SynapticonESC::on_writeSDO) until the motor is started/stopped or safety
triggers; it refuses them while the motor is started by another client.
Note: in config_mode (bus in PREOP) the drive may refuse Operation enabled.

The OS command objects 0x1023:1 (Command) and 0x1023:3 (Response) are 8-byte
arrays; the ecat master must declare them as ECT_UNSIGNED64 so that they are
exchanged as decimal little-endian integers.
"""

import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from .api import reply_cmd
from .base_cmd import SdoCmd

# object names, as exposed by the ecat master (see synapticon_esc.cpp)
OFFSET = 'Commutation_angle_offset'            # 0x2001
OFFSET_STATE = 'State_2'                       # 0x2009:1
PHASES_INV = 'Motor_phases_inverted'           # 0x2003:5 (0 normal, 1 inverted)
MOTOR_POS = 'Position_actual_value_x6064'     # 0x6064, motor encoder increments
ENC1_RES = 'Resolution'                       # 0x2110:3, motor encoder increments / rev
POLE_PAIRS = 'Pole_pairs'                     # 0x2003:1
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


def phases_str(inv) -> str:
    return 'inverted' if int(inv) else 'normal'


def offset_delta_deg(old, new):
    """Signed difference new - old in el. deg, wrapped to [-180, 180)."""
    d = (new - old) % (OFFSET_MAX + 1)
    if d > (OFFSET_MAX + 1) // 2:
        d -= OFFSET_MAX + 1
    return offset_to_deg(d)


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
        return self.read(OFFSET, OFFSET_STATE, PHASES_INV, METHOD, TORQUE_PCT)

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
                    'is the ecat master in run_mode (bus in OP) and the safety chain closed?')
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
        # and raise OsCmdCol: read it first; also refuse if a command is still
        # running, since writing now would put the drive in FAULT (OsCmdCol)
        status, _ = decode_os_response(int(self.read1(OS_RESPONSE)))
        if status > 3:
            raise SynapticonError(
                f'id {self.id}: another os command is in progress ({os_status_str(status)}), '
                f'refusing to send command {cmd}')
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


# ---------------------------------------------------------------------------
# output helpers

_ANSI = {'green': '\033[32m', 'yellow': '\033[33m', 'red': '\033[31m', 'bold': '\033[1m'}
_RESET = '\033[0m'

# |new - old| offset change thresholds [el. deg] for highlighting
DELTA_WARN_DEG = 5.0    # below: green
DELTA_BAD_DEG = 15.0    # above: red (cos(15 deg) = 0.966, i.e. ~3.4% torque loss)


def colorize(text, color, enable):
    return f'{_ANSI[color]}{text}{_RESET}' if enable and color else text


def print_table(rows, color=None, indent='  '):
    """Print rows (lists of cells); a cell may be a (text, color) tuple."""
    if color is None:
        color = sys.stdout.isatty()
    txt = lambda c: str(c[0] if isinstance(c, tuple) else c)
    widths = [max(len(txt(r[i])) for r in rows) for i in range(len(rows[0]))]
    for k, r in enumerate(rows):
        cells = []
        for i, c in enumerate(r):
            t = txt(c).ljust(widths[i])
            if k == 0:
                t = colorize(t, 'bold', color)
            elif isinstance(c, tuple):
                t = colorize(t, c[1], color)
            cells.append(t)
        print(indent + '   '.join(cells).rstrip())


def delta_color(delta_deg):
    a = abs(delta_deg)
    return 'green' if a < DELTA_WARN_DEG else 'yellow' if a < DELTA_BAD_DEG else 'red'


# ---------------------------------------------------------------------------
# calibration: every step runs on all drives in parallel, and the next step
# starts (after confirmation) only when all drives have completed it; a drive
# that fails drops out, the others continue

@dataclass
class CalibJob:
    drive: SynapticonDrive
    error: str = None
    aborted: bool = False
    touched: bool = False       # opmode changed: must be disabled / restored
    detected: bool = False      # offset detection completed
    # before
    old_offset: int = None
    old_phases_inv: int = None
    old_state: int = None
    old_opmode: int = None
    method: int = None
    current_pct: int = None
    drive_state: str = None
    enc_res: int = 0
    pole_pairs: int = 0
    pos0: int = None
    pos_last: int = None
    # during
    enable_info: dict = field(default_factory=dict)
    detected_phases_inv: int = None
    resp_offset: int = None
    motion: dict = field(default_factory=dict)  # step -> motor encoder increments
    # after
    new_offset: int = None
    new_phases_inv: int = None
    saved: bool = False

    @property
    def id(self):
        return self.drive.id

    @property
    def ok(self):
        return self.error is None and not self.aborted

    def mot_deg(self, incr):
        return incr * 360.0 / self.enc_res if self.enc_res else float('nan')

    def motion_str(self, step):
        if step not in self.motion:
            return '-'
        d = self.mot_deg(self.motion[step])
        return f'{d:+.2f}'

    def motion_el_str(self, step):
        if step not in self.motion:
            return '-'
        return f'{self.mot_deg(self.motion[step]) * self.pole_pairs:+.1f}'

    @property
    def delta_deg(self):
        if self.new_offset is None or self.old_offset is None:
            return None
        return offset_delta_deg(self.old_offset, self.new_offset)


class Calibration:

    def __init__(self, ids, method=None, current_pct=None, phase_order=True,
                 timeout=30.0, confirm=None, color=None):
        self.jobs = [CalibJob(SynapticonDrive(i, verbose=False)) for i in ids]
        self.method = method
        self.current_pct = current_pct
        self.phase_order = phase_order
        self.timeout = timeout
        self.confirm = confirm
        self.color = sys.stdout.isatty() if color is None else color
        self._reported = set()

    # infrastructure

    def active(self):
        return [j for j in self.jobs if j.ok]

    def _parallel(self, fn, jobs=None):
        jobs = self.active() if jobs is None else jobs
        if not jobs:
            return
        with ThreadPoolExecutor(max_workers=len(jobs)) as ex:
            futures = [(ex.submit(fn, j), j) for j in jobs]
            for f, j in futures:
                try:
                    f.result()
                except Exception as e:
                    if j.error is None:
                        j.error = str(e).removeprefix(f'id {j.id}: ')
        self._report_failures()

    def _report_failures(self):
        for j in self.jobs:
            if j.error is not None and j.id not in self._reported:
                self._reported.add(j.id)
                print(colorize(f'  [{j.id}] FAILED: {j.error}', 'red', self.color))

    def _step(self, title, question):
        """Print the step title, ask confirmation; False aborts all active drives."""
        ids = [j.id for j in self.active()]
        if not ids:
            return False
        print(colorize(f'\n== {title}', 'bold', self.color) + f'  ids {ids}')
        if self.confirm is None or self.confirm(f'{question}?'):
            return True
        for j in self.active():
            j.aborted = True
        print('  aborted by user')
        return False

    # per-drive steps (run in worker threads)

    def _prepare(self, j: CalibJob):
        d = j.drive
        info = d.read(OFFSET, OFFSET_STATE, PHASES_INV, METHOD, TORQUE_PCT,
                      OPMODE_DISPLAY, STATUSWORD, ENC1_RES, POLE_PAIRS, MOTOR_POS)
        j.old_offset = int(info[OFFSET])
        j.old_state = int(info[OFFSET_STATE])
        j.old_phases_inv = int(info[PHASES_INV])
        j.method = int(info[METHOD])
        j.current_pct = int(info[TORQUE_PCT])
        j.old_opmode = int(info[OPMODE_DISPLAY])
        j.drive_state = cia402_state(int(info[STATUSWORD]))
        j.enc_res = int(info[ENC1_RES])
        j.pole_pairs = int(info[POLE_PAIRS])
        j.pos0 = j.pos_last = int(info[MOTOR_POS])
        if j.drive_state == 'OPERATION_ENABLED':
            raise SynapticonError('drive already enabled (in use by another client?)')

    def _write_config(self, j: CalibJob):
        if self.method is not None:
            j.drive.write(METHOD, self.method)
            j.method = self.method
        if self.current_pct is not None:
            j.drive.write(TORQUE_PCT, self.current_pct)
            j.current_pct = self.current_pct

    def _enter_diag(self, j: CalibJob):
        j.touched = True
        j.drive.set_opmode(OPMODE_DIAGNOSTICS)

    def _enable(self, j: CalibJob):
        j.drive.enable()
        info = j.drive.read(STATUSWORD, OS_RESPONSE, OFFSET_STATE)
        status, _ = decode_os_response(int(info[OS_RESPONSE]))
        sw = int(info[STATUSWORD])
        j.enable_info = dict(state=f'{cia402_state(sw)} (0x{sw:04X})',
                             os=os_status_str(status),
                             offset_state=OFFSET_STATE_NAMES.get(int(info[OFFSET_STATE]), info[OFFSET_STATE]))

    def _motion(self, j: CalibJob, step):
        pos = int(j.drive.read1(MOTOR_POS))
        j.motion[step] = pos - j.pos_last
        j.pos_last = pos

    def _phase_order_det(self, j: CalibJob):
        status, payload = j.drive.os_command(OS_CMD_PHASE_ORDER, self.timeout)
        j.drive.check_os_result(OS_CMD_PHASE_ORDER, status, payload)
        j.detected_phases_inv = 1 if payload & 0xFF else 0
        self._motion(j, 'phase')

    def _offset_det(self, j: CalibJob):
        status, payload = j.drive.os_command(OS_CMD_OFFSET_DETECTION, self.timeout)
        j.drive.check_os_result(OS_CMD_OFFSET_DETECTION, status, payload)
        # offset is big-endian in response bytes 2 (MSB) and 3 (LSB), as in the
        # doc table (the doc example 0x...07F30001 is wrong); verified on hw:
        # payload 0x710D <-> 0x2001 = 3441 (0x0D71)
        j.resp_offset = ((payload & 0xFF) << 8) | ((payload >> 8) & 0xFF)
        j.detected = True
        self._motion(j, 'offset')

    def _finish(self, j: CalibJob):
        """Disable, restore the previous opmode (always, also on failure/abort)."""
        try:
            j.drive.disable()
            j.drive.wait_state('READY_TO_SWITCH_ON')
        finally:
            j.drive.sdo(wr={OPMODE: j.old_opmode})

    def _read_result(self, j: CalibJob):
        info = j.drive.read(OFFSET, OFFSET_STATE, PHASES_INV)
        j.new_offset = int(info[OFFSET])
        j.new_phases_inv = int(info[PHASES_INV])
        state = int(info[OFFSET_STATE])
        if state != OFFSET_STATE_VALID:
            raise SynapticonError(f'offset state {OFFSET_STATE_NAMES.get(state, state)} after detection')
        if j.resp_offset != j.new_offset:
            raise SynapticonError(f'offset in os response ({j.resp_offset}) differs from 0x2001 ({j.new_offset})')

    def _save(self, j: CalibJob):
        j.drive.save_params()
        j.saved = True

    # tables

    def _print_initial(self):
        rows = [['ID', 'offset', 'el. deg', 'phases', 'offset state', 'method',
                 'current %', 'opmode', 'drive state', 'pole pairs']]
        for j in self.jobs:
            if j.old_offset is None:
                continue
            rows.append([j.id, j.old_offset, f'{offset_to_deg(j.old_offset):.1f}',
                         phases_str(j.old_phases_inv),
                         OFFSET_STATE_NAMES.get(j.old_state, j.old_state),
                         j.method, j.current_pct, j.old_opmode, j.drive_state, j.pole_pairs])
        if len(rows) > 1:
            print_table(rows, self.color)

    def _print_enable(self):
        rows = [['ID', 'drive state', 'os status', 'offset state']]
        for j in self.active():
            rows.append([j.id, j.enable_info['state'], j.enable_info['os'], j.enable_info['offset_state']])
        if len(rows) > 1:
            print_table(rows, self.color)

    def _print_phase_order(self):
        rows = [['ID', 'detected', 'was', '', 'motor deg', 'el. deg']]
        for j in self.active():
            changed = j.detected_phases_inv != j.old_phases_inv
            rows.append([j.id, phases_str(j.detected_phases_inv), phases_str(j.old_phases_inv),
                         ('CHANGED', 'red') if changed else ('unchanged', 'green'),
                         j.motion_str('phase'), j.motion_el_str('phase')])
        if len(rows) > 1:
            print_table(rows, self.color)

    def _print_offset_det(self):
        rows = [['ID', 'detected offset', 'el. deg', 'motor deg', 'motion el. deg']]
        for j in self.active():
            rows.append([j.id, j.resp_offset, f'{offset_to_deg(j.resp_offset):.1f}',
                         j.motion_str('offset'), j.motion_el_str('offset')])
        if len(rows) > 1:
            print_table(rows, self.color)

    def print_summary(self):
        print(colorize('\n== summary', 'bold', self.color))
        rows = [['ID', 'result', 'old offset', 'new offset', 'old el. deg', 'new el. deg',
                 'delta el. deg', 'phases', 'motion el. deg', 'saved']]
        for j in self.jobs:
            if j.error is not None:
                result = ('FAILED', 'red')
            elif j.aborted or not j.detected:
                result = ('aborted', 'yellow')
            else:
                result = ('ok', 'green')
            delta = j.delta_deg
            if j.new_phases_inv is not None and j.new_phases_inv != j.old_phases_inv:
                phases = (f'{phases_str(j.old_phases_inv)} -> {phases_str(j.new_phases_inv)}', 'red')
            else:
                phases = phases_str(j.old_phases_inv) if j.old_phases_inv is not None else '-'
            rows.append([
                j.id, result,
                j.old_offset if j.old_offset is not None else '-',
                j.new_offset if j.new_offset is not None else '-',
                f'{offset_to_deg(j.old_offset):.1f}' if j.old_offset is not None else '-',
                f'{offset_to_deg(j.new_offset):.1f}' if j.new_offset is not None else '-',
                (f'{delta:+.1f}', delta_color(delta)) if delta is not None else '-',
                phases,
                j.motion_el_str('offset'),
                'yes' if j.saved else 'no',
            ])
        print_table(rows, self.color)
        for j in self.jobs:
            if j.error is not None:
                print(colorize(f'  [{j.id}] {j.error}', 'red', self.color))
        print(f'  delta: {colorize(f"< {DELTA_WARN_DEG:g}", "green", self.color)}, '
              f'{colorize(f"< {DELTA_BAD_DEG:g}", "yellow", self.color)}, '
              f'{colorize(f">= {DELTA_BAD_DEG:g}", "red", self.color)} el. deg')

    # driver

    def run(self):
        """Run the procedure; returns the list of CalibJob."""
        print(colorize('\n== current state', 'bold', self.color))
        self._parallel(self._prepare)
        self._print_initial()
        try:
            if self.method is not None or self.current_pct is not None:
                if not self._step('configuration',
                                  f'write method={self.method}, current %={self.current_pct}'):
                    return self.jobs
                self._parallel(self._write_config)

            if not self._step(f'opmode {OPMODE_DIAGNOSTICS} (diagnostics)', 'set opmode'):
                return self.jobs
            self._parallel(self._enter_diag)

            if not self._step('enable', 'enable drives (motors will be POWERED)'):
                return self.jobs
            self._parallel(self._enable)
            self._print_enable()

            if self.phase_order:
                if not self._step('phase order detection (cmd 4)', 'run phase order detection (motors may move)'):
                    return self.jobs
                self._parallel(self._phase_order_det)
                self._print_phase_order()

            if not self._step('commutation offset detection (cmd 5)', 'run offset detection (motors may ROTATE)'):
                return self.jobs
            self._parallel(self._offset_det)
            self._print_offset_det()

        finally:
            touched = [j for j in self.jobs if j.touched]
            if touched:
                print(colorize('\n== disable, restore opmode', 'bold', self.color) +
                      f'  ids {[j.id for j in touched]}')
                errors = {j.id: j.error for j in touched}
                for j in touched:
                    j.error = None
                self._parallel(self._finish, touched)
                for j in touched:
                    if j.error is not None:
                        print(colorize(f'  [{j.id}] WARNING: could not disable / restore: {j.error}',
                                       'red', self.color))
                    if errors[j.id] is not None:
                        j.error = errors[j.id]
            self._parallel(self._read_result, [j for j in self.jobs if j.ok and j.detected])
        return self.jobs

    def save(self):
        jobs = [j for j in self.jobs if j.ok and j.detected]
        self._parallel(self._save, jobs)
        return [j for j in jobs if j.saved]
