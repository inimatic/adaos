"""Run isolated RTC/YWS fault qualification with managed scratch and evidence."""
import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import sys

from adaos.services.storage_hygiene import managed_storage_run


def main():
    root = Path(__file__).resolve().parents[2]
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--task', default=f'.tmp/channel-reliability-{stamp}')
    parser.add_argument('--output', default=f'e2e/artifacts/channel-reliability-{stamp}')
    parser.add_argument('--initial-delay-ms', type=int, default=6500)
    parser.add_argument('--compression', action='store_true')
    parser.add_argument('--sidecar-continuity', action='store_true',
                        help='Real Chrome/Go/aiortc loopback continuity profile (synthetic Root/Core business endpoints).')
    parser.add_argument('--go-sidecar-binary', type=Path,
                        help='Exact isolated adaosd binary built from the candidate revision.')
    parser.add_argument('--pressure-seconds', type=int, default=20,
                        help='Bounded CPU/IO + real protocol sample duration; use 7200 on a dedicated RC1 stand.')
    parser.add_argument('--idle-seconds', type=int, default=0,
                        help='Idle continuity soak; use 28800 on a dedicated RC1 stand.')
    args = parser.parse_args()
    if args.sidecar_continuity and (args.go_sidecar_binary is None or not args.go_sidecar_binary.is_file()):
        parser.error('--sidecar-continuity requires --go-sidecar-binary')
    if not 0 <= args.pressure_seconds <= 7200 or not 0 <= args.idle_seconds <= 28800:
        parser.error('pressure/idle duration outside bounded qualification profile')
    task, output = ((root / value).resolve() for value in (args.task, args.output))
    if not task.is_relative_to((root / '.tmp').resolve()) or not output.is_relative_to((root / 'e2e/artifacts').resolve()):
        parser.error('scratch must be under .tmp/ and output under e2e/artifacts/')
    env = dict(os.environ, ADAOS_CHANNEL_TASK=str(task), ADAOS_E2E_OUTPUT=str(output),
               ADAOS_E2E_PYTHON=sys.executable, ADAOS_CHANNEL_INITIAL_DELAY_MS=str(args.initial_delay_ms),
               ADAOS_CHANNEL_COMPRESSION='1' if args.compression else '0')
    if args.sidecar_continuity:
        env['ADAOS_E2E_GO_SIDECAR_BINARY'] = str(args.go_sidecar_binary.resolve())
        env['PYTHONPATH'] = str(root / 'src') + (os.pathsep + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')
        env['ADAOS_E2E_PRESSURE_SECONDS'] = str(args.pressure_seconds)
        env['ADAOS_E2E_IDLE_SECONDS'] = str(args.idle_seconds)
        if os.name == 'nt':
            env.setdefault('ADAOS_E2E_BROWSER_EXECUTABLE', 'C:/Program Files/Google/Chrome/Application/chrome.exe')
    try:
        with managed_storage_run(task, owner='e2e.channel-reliability', retention_class='e2e_run',
                                 success_retain_seconds=0, failure_retain_seconds=7*86400), \
             managed_storage_run(output, owner='e2e.channel-reliability', retention_class='e2e_run',
                                 success_retain_seconds=14*86400, failure_retain_seconds=14*86400):
            command = ([sys.executable, '-m', 'pytest', '-vv', '--basetemp='+str(task/'pytest'),
                        '--junitxml='+str(output/'junit.xml'),
                        str(root/'tests/test_realtime_continuity_integrated.py')]
                       if args.sidecar_continuity else
                       ['node', str(root/'e2e/stand/browser/channel-reliability-regression.mjs')])
            result = subprocess.run(command, cwd=root, env=env, capture_output=True,
                                    timeout=240 + args.pressure_seconds + args.idle_seconds)
            (output/'runner.stdout.log').write_bytes(result.stdout)
            (output/'runner.stderr.log').write_bytes(result.stderr)
            print(result.stdout.decode('utf-8', errors='replace').strip())
            if result.returncode:
                raise subprocess.CalledProcessError(result.returncode, command)
    except subprocess.CalledProcessError as exc:
        print(f'Qualification failed; retained evidence: {output}', file=sys.stderr)
        return exc.returncode
    print(f'Evidence: {output}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
