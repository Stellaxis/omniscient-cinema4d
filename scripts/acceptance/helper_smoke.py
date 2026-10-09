"""Exercise the packaged helper IPC and embedded broker, without C4D or a phone."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import urllib.request
from archive_support import extract_package


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--package', required=True, type=Path)
    parser.add_argument('--output-dir', required=True, type=Path)
    args = parser.parse_args()
    output = args.output_dir.resolve()
    if output.exists():
        parser.exit(1, 'Use a fresh helper-smoke output directory\n')
    output.mkdir(parents=True)
    report = {'scope': 'Real packaged helper IPC/broker only; no C4D native video or phone acceptance',
              'package_sha256': hashlib.sha256(args.package.read_bytes()).hexdigest(), 'checks': [], 'status': 'running'}
    helper = control = broker = writer = None
    transport = tempfile.TemporaryDirectory(prefix='c4d-ipc-')
    try:
        plugin, manifest = extract_package(args.package.resolve(), output / 'install')
        report['helper_source'] = manifest['helper_source']
        for key in list(os.environ):
            if key.startswith('OMNISCIENT_'):
                del os.environ[key]
        sys.path.insert(0, str(plugin / 'lib'))
        from stream.artifacts import bundled_helper
        from stream.helper_control_client import HelperControlClient
        from stream.helper_process import HelperProcess, HelperProcessConfig
        from stream.models import StreamConfig
        from stream.shared_memory import SharedMemoryWriter
        from stream.signaling_server import LocalSignalingServer
        broker = LocalSignalingServer(preferred_port=0)
        os.environ['OMNISCIENT_C4D_ADVERTISED_IP'] = '127.0.0.1'
        url = broker.ensure_running()
        if not url:
            raise RuntimeError('Bundled broker did not start')
        with urllib.request.urlopen(url + '/pair/webrtc/ready?session=helper-smoke', timeout=2) as response:
            if 'peerByRole' not in json.loads(response.read()):
                raise RuntimeError('Broker ready endpoint is incompatible')
        report['checks'].append({'name': 'embedded_broker', 'status': 'passed'})
        path = Path(transport.name)
        writer = SharedMemoryWriter(str(path / 'viewport.shm'))
        if not writer.open():
            raise RuntimeError('Shared-memory ring did not open')
        executable = bundled_helper()
        if not executable or not Path(executable).is_relative_to(plugin):
            raise RuntimeError('Helper discovery escaped the extracted install')
        helper = HelperProcess(HelperProcessConfig(executable_path=executable,
            shared_memory_path=str(path / 'viewport.shm'), socket_path=str(path / 'helper.sock'),
            tcp_port=0, use_webrtc=True, signaling_url=url, session_id='helper-smoke',
            env_overrides={'OMNISCIENT_REMOTE_APP': 'c4d'}))
        if not helper.start() or not helper.wait_until_ready(timeout_s=30):
            raise RuntimeError('Packaged helper did not become ready')
        control = HelperControlClient(socket_path=str(path / 'helper.sock'))
        if not control.connect():
            raise RuntimeError('Packaged helper control socket did not connect')
        report['checks'].append({'name': 'bundled_helper_startup', 'status': 'passed'})
        config = StreamConfig(width=320, height=180, target_fps=30, viewport_enabled=False)
        commands = [('controls_only_start', lambda: control.start(config, session_id='helper-smoke', signaling_url=url)),
                    ('pause', control.pause)]
        for name, operation in commands:
            response = operation()
            if not response or not response.success:
                raise RuntimeError(name + ' was rejected')
            report['checks'].append({'name': name, 'status': 'passed'})
        config.viewport_enabled = True
        response = control.configure(config)
        if not response or not response.success:
            raise RuntimeError('Video resume configuration was rejected')
        report['checks'].append({'name': 'configure_video_resume', 'status': 'passed'})
        for name, operation in [('resume', control.resume), ('keyframe', control.request_keyframe), ('status', control.status), ('stop', control.stop)]:
            response = operation()
            if not response or not response.success:
                raise RuntimeError(name + ' was rejected')
            report['checks'].append({'name': name, 'status': 'passed'})
        report['status'] = 'passed'
    except Exception as error:
        report['status'] = 'failed'
        report['error'] = str(error)
    finally:
        if control:
            control.close()
        if helper:
            helper.stop()
        if writer:
            writer.close()
        if broker:
            broker.stop()
        transport.cleanup()
        report['helper_stopped'] = helper is None or not helper.is_running()
        report['broker_stopped'] = broker is None or broker._thread is None
        if not report['helper_stopped'] or not report['broker_stopped']:
            report['status'] = 'failed'
        (output / 'summary.json').write_text(json.dumps(report, indent=2) + '\n')
        print(f'Helper smoke: {report["status"]}; report {output / "summary.json"}')
    return 0 if report['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
