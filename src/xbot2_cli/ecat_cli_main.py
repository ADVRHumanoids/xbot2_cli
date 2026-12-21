import argparse
import argcomplete
from xbot2_cli.ecat_context import Context

from argcomplete.completers import ChoicesCompleter

def main():

    context = Context()

    parser = argparse.ArgumentParser(description="ECAT CLI")
    parser.add_argument('--uri', type=str, required=False, help='URI of the ECAT master')
    parser.add_argument('--update-cache', action='store_true', help='Update autocompletion cache')

    subparsers = parser.add_subparsers(dest='command', help='Available commands')

    # config command
    config_parser = subparsers.add_parser('config', help='Configuration operations')
    # config_subparsers = config_parser.add_subparsers(dest='subcommand', help='Configuration subcommands')

    # config uri
    config_parser.add_argument('name', type=str, choices=['uri',], help='Option name')
    config_parser.add_argument('value', type=str, nargs='?', help='Option value (leave empty to print)')
    config_parser.set_defaults(func=context.set_config_or_print)

    # sdo command
    sdo_parser = subparsers.add_parser('sdo', help='SDO operations')
    sdo_subparsers = sdo_parser.add_subparsers(dest='subcommand', help='SDO subcommands')

    # sdo list
    sdo_list_parser = sdo_subparsers.add_parser('list', help='List SDOs')
    sdo_list_parser.add_argument('--id', type=int, required=True, help='ID of the ECAT slave')
    sdo_list_parser.set_defaults(func=context.list_sdo)

    # sdo read
    sdo_read_parser = sdo_subparsers.add_parser('read', help='Read SDO')
    sdo_read_parser.add_argument('name', nargs='+', help='Name of the SDO to read') \
        .completer=ChoicesCompleter(context.sdo_list)
    sdo_read_parser.add_argument('--id', nargs='+', type=int, help='ID of the ECAT slave')
    sdo_read_parser.set_defaults(func=context.read_sdo)

    # sdo write
    sdo_write_parser = sdo_subparsers.add_parser('write', help='Write SDO')
    sdo_write_parser.add_argument('name', type=str, help='name of the SDO to write') \
        .completer=ChoicesCompleter(context.sdo_list)
    sdo_write_parser.add_argument('value', type=str, help='Value to write to the SDO')
    sdo_write_parser.add_argument('--id', nargs='+', type=int, help='ID of the ECAT slave')
    sdo_write_parser.set_defaults(func=context.write_sdo)

    # sdo cmd
    cmd_parser = subparsers.add_parser('cmd', help='Send cmd via SDO')
    cmd_parser.add_argument('cmd', type=str, choices=context.cmd_dict.keys(), help='Command name')
    cmd_parser.add_argument('--id', nargs='+', type=int, required=True, help='ID of the ECAT slave')
    cmd_parser.set_defaults(func=context.exec_cmd)

    # synapticon offset angle
    offset_parser = subparsers.add_parser('synapticon_offset_angle',
        help='Read, write or calibrate the commutation angle offset of Synapticon drives')
    offset_parser.add_argument('action', choices=['read', 'write', 'calibrate'], help='Action')
    offset_parser.add_argument('value', type=str, nargs='?', help='Offset to write [0-4095] (write only)')
    offset_parser.add_argument('--id', nargs='+', type=int, help='ID of the ECAT slave (required for write/calibrate)')
    offset_parser.add_argument('--method', type=int, choices=[0, 1, 2], help='Measurement method (0x2009:3, calibrate only)')
    offset_parser.add_argument('--torque-pct', type=int, help='Applied percent of rated current [0-100] (0x2009:2, calibrate only)')
    offset_parser.add_argument('--skip-phase-order', action='store_true', help='Skip motor phase order detection (calibrate only)')
    offset_parser.add_argument('--timeout', type=float, default=30.0, help='Timeout of each OS command [s] (calibrate only)')
    offset_parser.add_argument('--save', action='store_true', help='Save parameters to flash afterwards')
    offset_parser.add_argument('--yes', '-y', action='store_true', help='Do not ask for confirmation')
    offset_parser.set_defaults(func=context.synapticon_offset_angle)

    # list command
    list_parser = subparsers.add_parser('list', help='List available items')
    list_parser.set_defaults(func=context.list_id)

    # describe command
    describe_parser = subparsers.add_parser('describe', help='Show full slave description')
    describe_parser.set_defaults(func=context.get_slave_description)

    argcomplete.autocomplete(parser)

    args = parser.parse_args()

    if args.uri:
        context.set_uri(args)

    if args.update_cache:
        context.update_cache()
        return

    if hasattr(args, 'func'):
        args.func(args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()