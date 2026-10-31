#!/usr/bin/env python3

"""
 Program: TermInfo-Export-GhosTTY
    Name: Andrew Dixon            File: TermInfo-Export-GhosTTY.py
    Date: 11 Feb 2026
   Notes: Install Ghostty terminfo on SSH targets.

   Usage:
    python3 TermInfo-Export-GhosTTY.py server system service
    python3 TermInfo-Export-GhosTTY.py server --verify
    python3 TermInfo-Export-GhosTTY.py server --system
    python3 TermInfo-Export-GhosTTY.py server --system --verify
    python3 TermInfo-Export-GhosTTY.py server.example.com -i ~/.ssh/server_key -p 21234

  Copyright (c) 2026 Andrew Dixon

   This file is part of Useful_Scripts.
   Licensed under the GNU Lesser General Public License v2.1.
   See the LICENSE file at the project root for details.

........1.........2.........3.........4.........5.........6.........7.........8.........9.........0.........1.........2.........3..
"""

import argparse
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys


def main(args=None) -> int:
  """Install and verify each target, or only verify when requested.

  Return a nonzero status if any requested operation fails.
  """

  options = parseArgs(args)

  if options.system:
    return systemMain(options)

  source = None

  # Extract once before connecting so every target receives the same definition.
  if not options.verify:
    source = getSource()

    if source is None:
      return 1

  failed = False

  for target in options.targets:
    if not options.verify:
      print(f'{target}: installing xterm-ghostty...', flush=True)
      result = runRemote(target, options, 'tic -x -', source)

      if result is None:
        failed = True
        continue

      showDiagnostics(target, 'install', result)

      if result.returncode != 0:
        print(f'{target}: installation FAILED (exit {result.returncode})')
        failed = True

        # An existing definition could pass verification despite this failed install.
        continue

      print(f'{target}: installation OK')

    print(f'{target}: verifying xterm-ghostty...', flush=True)
    result = runRemote(target, options, 'infocmp xterm-ghostty', verify=True)

    if result is None:
      failed = True
      continue

    showDiagnostics(target, 'verify', result)

    if result.returncode != 0:
      print(f'{target}: verification FAILED (exit {result.returncode})')
      failed = True

    else:
      print(f'{target}: verification OK')

  return int(failed)


def systemMain(options: argparse.Namespace) -> int:
  """Install into each target's system database and compare its definition."""
  source = getSource(onePerLine=True)

  if source is None:
    return 1

  expected = normalizeDefinition(source)
  if not expected:
    print('Local terminfo extraction FAILED (no xterm-ghostty capabilities).', file=sys.stderr)
    return 1

  failed = False

  for target in options.targets:
    print(f'{target}: discovering system terminfo database...', flush=True)
    destination = systemDestination(target, options)

    if destination is None:
      failed = True

      continue

    if not options.verify:
      print(f'{target}: installing xterm-ghostty system-wide...', flush=True)
      temporaryFile = stageSource(target, options, source)

      if temporaryFile is None:
        failed = True

        continue

      try:
        command = f'tic -x -o {shlex.quote(destination)} {shlex.quote(temporaryFile)}'
        result = runSudo(target, options, command)

        if result is None or result.returncode != 0:
          print(f'{target}: system installation FAILED')
          failed = True

          continue

        print(f'{target}: system installation OK')

      finally:
        if not cleanupSource(target, options, temporaryFile):
          failed = True

    print(f'{target}: verifying system xterm-ghostty...', flush=True)
    command = f'infocmp -x -1 -A {shlex.quote(destination)} xterm-ghostty'
    result = runRemote(target, options, command)

    if result is None:
      failed = True

      continue

    showDiagnostics(target, 'verify', result, showOutput=False)

    if result.returncode != 0:
      print(f'{target}: system verification FAILED (infocmp exit {result.returncode})')
      failed = True

    elif (actual := normalizeDefinition(result.stdout)) != expected:
      differences = set(expected) ^ set(actual)
      names = sorted({re.split(r'[=#@]', capability, maxsplit=1)[0] for capability in differences})
      summary = ', '.join(names[:12])

      if len(names) > 12:
        summary += f' (+{len(names) - 12} more)'

      print(f'{target}: system verification FAILED (capabilities differ: {summary})')
      failed = True

    else:
      print(f'{target}: system verification OK')

  return int(failed)


def systemDestination(target: str, options: argparse.Namespace) -> str | None:
  """Accept tic's selected write location only if users search that database."""

  locations = runRemote(target, options, 'unset TERMINFO TERMINFO_DIRS; infocmp -D')

  if locations is None:
    return None

  showDiagnostics(target, 'database lookup', locations, showOutput=False)

  if locations.returncode != 0:
    print(f'{target}: system database discovery FAILED')

    return None

  selected = runSudo(target, options, 'tic -D', captureResult=True)

  if selected is None or selected.returncode != 0:
    print(f'{target}: system database discovery FAILED (sudo or tic)')

    return None

  # The marker separates tic's output from an interactive sudo prompt.
  lines = [line.strip() for line in selected.stdout.decode(errors='replace').splitlines()]
  try:
    start = lines.index('GHOSTTY_DB_BEGIN') + 1
    end = lines.index('GHOSTTY_DB_END', start)

  except ValueError:
    print(f'{target}: system database discovery FAILED (invalid tic output)')

    return None

  paths = lines[start:end]
  known = {line.strip() for line in locations.stdout.decode(errors='replace').splitlines()}

  if not paths:
    print(f'{target}: system database discovery FAILED (no tic location)')

    return None

  destination = paths[0]
  if Path(destination).name in {'.terminfo', '.terminfo.db'} or destination not in known:
    print(
      f'{target}: system database discovery FAILED (unsafe or non-system location: {destination})'
    )

    return None

  return destination


def normalizeDefinition(source: bytes) -> tuple[str, ...]:
  """Compare capability values across infocmp output formats."""

  lines = [line.strip().removesuffix(',') for line in source.decode(errors='replace').splitlines()]
  lines = [line for line in lines if line and not line.startswith('#')]

  if not lines or 'xterm-ghostty' not in lines[0].split(',', 1)[0].split('|'):
    return ()

  capabilities = []
  for line in lines[1:]:
    if '=' in line:
      name, value = line.split('=', 1)
      capabilities.append(f'{name}={normalizeString(value)}')

    elif '#' in line:
      name, value = line.split('#', 1)
      if value.lower().startswith('0x'):

        number = int(value, 16)
      elif len(value) > 1 and value.startswith('0'):

        number = int(value, 8)
      else:

        number = int(value)
      capabilities.append(f'{name}#{number}')

    else:
      capabilities.append(line)

  return tuple(sorted(capabilities))


def normalizeString(value: str) -> str:
  """Decode standard terminfo escapes before comparing string capabilities."""

  escapes = {
    'E': '\x1b',
    'e': '\x1b',
    'n': '\n',
    'l': '\n',
    'r': '\r',
    't': '\t',
    'b': '\b',
    'f': '\f',
    's': ' ',
    ':': ':',
    ',': ',',
    '^': '^',
    '\\': '\\',
  }

  output = []
  index = 0

  while index < len(value):
    character = value[index]

    if character == '\\' and index + 1 < len(value):
      index += 1
      character = value[index]

      if character in '01234567':
        digits = character

        while len(digits) < 3 and index + 1 < len(value) and value[index + 1] in '01234567':
          index += 1
          digits += value[index]

        output.append(chr(int(digits, 8)))

      else:
        output.append(escapes.get(character, '\\' + character))

    elif character == '^' and index + 1 < len(value):
      index += 1
      character = value[index]
      output.append('\x7f' if character == '?' else chr(ord(character) & 0x1F))

    else:
      output.append(character)

    index += 1

  return ''.join(output)


def stageSource(target: str, options: argparse.Namespace, source: bytes) -> str | None:
  """Transfer source to a private remote temporary file without sudo."""

  command = (
    'umask 077; temporaryFile=$(mktemp "${TMPDIR:-/tmp}/ghostty-terminfo.XXXXXXXX") || exit 1; '
    'if chmod 600 "$temporaryFile" && cat > "$temporaryFile"; then '
    'printf "GHOSTTY_TEMP=%s\\n" "$temporaryFile"; '
    'else rm -f "$temporaryFile"; exit 1; fi'
  )

  result = runRemote(target, options, command, source, noTty=True)

  if result is None:
    return None

  showDiagnostics(target, 'source transfer', result, showOutput=False)
  paths = [
    line.removeprefix('GHOSTTY_TEMP=')

    for line in result.stdout.decode(errors='replace').splitlines()

    if line.startswith('GHOSTTY_TEMP=')
  ]

  if (
    len(paths) != 1
    or not Path(paths[0]).is_absolute()
    or re.fullmatch(r'ghostty-terminfo\.[A-Za-z0-9]{8}', Path(paths[0]).name) is None
  ):
    print(f'{target}: source transfer FAILED (invalid temporary path)')

    return None

  if result.returncode != 0:
    cleanupSource(target, options, paths[0])
    print(f'{target}: source transfer FAILED')

    return None

  return paths[0]


def cleanupSource(target: str, options: argparse.Namespace, temporaryFile: str) -> bool:
  """Remove only the temporary source file created for this target."""

  result = runRemote(target, options, f'rm -f {shlex.quote(temporaryFile)}')
  if result is None:
    print(f'{target}: WARNING: could not remove temporary file {temporaryFile}', file=sys.stderr)

    return False

  elif result.returncode != 0:
    showDiagnostics(target, 'cleanup', result)
    print(f'{target}: WARNING: could not remove temporary file {temporaryFile}', file=sys.stderr)

    return False

  return True


def runSudo(
  target: str, options: argparse.Namespace, remoteCommand: str, captureResult: bool = False
) -> subprocess.CompletedProcess[bytes] | None:
  """Run remote sudo with a prompt on a TTY, or non-interactively without one."""

  interactive = sys.stdin.isatty()
  sudoOptions = '-H' if interactive else '-n -H'
  sudoCommand = f'sudo {sudoOptions} {remoteCommand}'

  if captureResult:
    command = (
      f'unset TERMINFO TERMINFO_DIRS; locations=$({sudoCommand}) || exit; '
      'printf "\\nGHOSTTY_DB_BEGIN\\n%s\\nGHOSTTY_DB_END\\n" "$locations"'
    )

  else:
    command = f'unset TERMINFO TERMINFO_DIRS; {sudoCommand}'

  if not interactive:
    result = runRemote(target, options, command)

    if result is not None:
      showDiagnostics(target, 'sudo', result, showOutput=remoteCommand != 'tic -D')

      if result.returncode != 0:
        print(
          f'{target}: privileged command FAILED; sudo cannot prompt without a terminal',
          file=sys.stderr,
        )

    return result

  sshArgs = sshCommand(target, options, command)
  sshArgs.insert(1, '-tt')

  try:
    with subprocess.Popen(sshArgs, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
      output = bytearray()
      assert process.stdout is not None
      while chunk := os.read(process.stdout.fileno(), 4096):
        output.extend(chunk)
        sys.stdout.buffer.write(chunk)
        sys.stdout.flush()

      return subprocess.CompletedProcess(sshArgs, process.wait(), bytes(output), b'')

  except OSError as error:
    print(f'{target}: SSH or sudo FAILED: {error}', file=sys.stderr)

    return None


def sshCommand(target: str, options: argparse.Namespace, remoteCommand: str) -> list[str]:
  """Build an OpenSSH command, leaving host and account resolution to SSH."""

  command = ['ssh']

  if options.identity is not None:
    command.extend(['-i', str(options.identity.expanduser())])

  if options.port is not None:
    command.extend(['-p', str(options.port)])

  command.extend([target, remoteCommand])

  return command


def showDiagnostics(target, step, result, showOutput=True) -> None:
  """Display command output and classify stderr using the exit status."""

  if showOutput and result.stdout:
    sys.stdout.buffer.write(result.stdout)
    sys.stdout.flush()

  if result.stderr:
    # tic can emit warnings while still installing successfully.
    label = 'WARNING' if result.returncode == 0 else 'DETAIL'
    print(f'{target}: {step} {label}:', file=sys.stderr)
    sys.stderr.buffer.write(result.stderr)

    if not result.stderr.endswith(b'\n'):
      print(file=sys.stderr)

    sys.stderr.flush()


def getSource(onePerLine: bool = False) -> bytes | None:
  """Return the local extended terminfo source, or None on failure."""

  try:
    command = ['infocmp', '-x']

    if onePerLine:
      command.append('-1')

    command.append('xterm-ghostty')
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)

  except OSError as error:
    print(f'Local infocmp FAILED: {error}', file=sys.stderr)

    return None

  # The source is passed to SSH later; only diagnostics belong on the console.
  showDiagnostics('local', 'infocmp', result, showOutput=False)

  if result.returncode != 0 or not result.stdout:
    print('Local terminfo extraction FAILED.', file=sys.stderr)

    return None

  return result.stdout


def runRemote(
  target: str,
  options: argparse.Namespace,
  remoteCommand: str,
  source: bytes | None = None,
  verify: bool = False,
  noTty: bool = False,
) -> subprocess.CompletedProcess[bytes] | None:
  """Run a remote command and return its result, or None if SSH cannot start."""

  try:
    command = sshCommand(target, options, remoteCommand)

    if noTty:
      command.insert(1, '-T')

    return subprocess.run(
      command,
      input=source,
      # Successful verification needs only the exit status, not the definition.
      stdout=subprocess.DEVNULL if verify else subprocess.PIPE,
      stderr=subprocess.PIPE,
      check=False,
    )

  except OSError as error:
    print(f'{target}: SSH FAILED: {error}', file=sys.stderr)

    return None


def parseArgs(args=None) -> argparse.Namespace:
  """Parse targets and optional SSH overrides from command-line arguments."""
  parser = argparse.ArgumentParser(
    description='Install and verify the local xterm-ghostty terminfo definition over SSH.'
  )

  parser.add_argument('targets', nargs='+', help='SSH aliases or hostnames')
  parser.add_argument('-i', '--identity', type=Path, help='SSH private key file')
  parser.add_argument('-p', '--port', type=int, help='override the SSH port')
  parser.add_argument('--verify', action='store_true', help='check existing installations only')
  parser.add_argument(
    '--system', action='store_true', help='install or verify in the remote system database'
  )

  parsed = parser.parse_args(args)

  if parsed.port is not None and not 1 <= parsed.port <= 65535:
    parser.error('port must be between 1 and 65535')

  return parsed


# If the TermInfo-Export-GhosTTY.py is run (instead of imported as a module),
#   call the main() function:
if __name__ == '__main__':
  # Return the exit code to the OS.
  raise SystemExit(main())
