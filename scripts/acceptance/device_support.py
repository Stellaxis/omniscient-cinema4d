"""Physical-phone acceptance helpers. Signing/device identifiers stay in memory."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import signal
import subprocess
from datetime import datetime, timezone

BUNDLE = 'com.stellaxis.omniscient.ios.debug'


def redact(value):
    value = re.sub(r'\b[0-9a-fA-F]{40}\b', '<hash>', str(value))
    value = re.sub(r'\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b', '<identifier>', value)
    value = re.sub(r'\b[0-9a-fA-F]{8}-[0-9a-fA-F]{16}\b', '<device>', value)
    return '\n'.join('<signing detail>' if any(marker in line for marker in (
        'Signing Identity:', 'Provisioning Profile:', 'Apple Development:')) else line
        for line in value.splitlines())


def device_call(args, timeout=60):
    result = subprocess.run(['xcrun', 'devicectl', *args, '--timeout', str(timeout), '--json-output', '-'],
                            capture_output=True, text=True, timeout=timeout + 10)
    if result.returncode:
        raise RuntimeError(f'devicectl {args[0]} failed ({result.returncode}); unlock the selected phone and check Developer Mode/pairing')
    return json.loads(result.stdout)


def select_phone(name):
    payload = device_call(['list', 'devices'])
    matches = [d for d in payload['result']['devices'] if d.get('deviceProperties', {}).get('name') == name]
    if len(matches) != 1:
        raise RuntimeError(f'Expected exactly one phone named {name!r}; found {len(matches)}')
    phone = matches[0]
    connection = phone.get('connectionProperties', {})
    if connection.get('pairingState') != 'paired' or connection.get('tunnelState') != 'connected':
        raise RuntimeError('Selected phone must be paired, connected and unlocked')
    return phone


def validate_app(app, phone):
    info = plistlib.loads((app / 'Info.plist').read_bytes())
    if info.get('CFBundleIdentifier') != BUNDLE:
        raise RuntimeError('Only the dedicated diagnostic Debug bundle may be installed')
    profile = plistlib.loads(subprocess.check_output(
        ['security', 'cms', '-D', '-i', str(app / 'embedded.mobileprovision')], stderr=subprocess.DEVNULL))
    entitlements = profile.get('Entitlements', {})
    device_id = phone.get('hardwareProperties', {}).get('udid')
    if not device_id or device_id not in profile.get('ProvisionedDevices', []):
        raise RuntimeError('Existing development profile does not include the selected phone')
    if profile['ExpirationDate'] <= datetime.now(timezone.utc).replace(tzinfo=None) or not entitlements.get('get-task-allow'):
        raise RuntimeError('Diagnostic app needs an unexpired development profile')
    team = entitlements.get('com.apple.developer.team-identifier')
    if entitlements.get('application-identifier') != str(team) + '.' + BUNDLE:
        raise RuntimeError('Profile team/bundle identifier mismatch')
    visible = subprocess.check_output(['security', 'find-identity', '-v', '-p', 'codesigning'], text=True)
    if not any(hashlib.sha1(cert).hexdigest().upper() in visible.upper() for cert in profile.get('DeveloperCertificates', [])):
        raise RuntimeError('Profile development identity is not visible in this host context')
    signature = subprocess.run(['codesign', '--verify', '--deep', '--strict', str(app)], capture_output=True)
    if signature.returncode:
        raise RuntimeError('Diagnostic app signature verification failed')
    details = subprocess.run(['codesign', '-d', '--verbose=4', str(app)], capture_output=True, text=True)
    if f'TeamIdentifier={team}' not in details.stderr:
        raise RuntimeError('Signed app team does not match its profile')
    return {'bundle_id': BUNDLE, 'version': info.get('CFBundleShortVersionString'),
            'build': info.get('CFBundleVersion'), 'executable_sha256': hashlib.sha256((app / info['CFBundleExecutable']).read_bytes()).hexdigest()}


def stop_owned(process):
    if process is None or process.poll() is not None:
        return
    os.killpg(process.pid, signal.SIGINT)
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)
