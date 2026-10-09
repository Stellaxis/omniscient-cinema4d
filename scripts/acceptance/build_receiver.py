"""Build the current physical acceptance receiver using existing signing only."""
import argparse
import hashlib
import json
from pathlib import Path
import plistlib
import subprocess
from device_support import redact, stop_owned


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ios-repo', type=Path, required=True)
    parser.add_argument('--derived-data', type=Path)
    parser.add_argument('--output-dir', type=Path, required=True)
    args = parser.parse_args()
    repo = args.ios_repo.resolve()
    output = args.output_dir.resolve()
    if output.exists():
        parser.exit(1, 'Use a fresh receiver-build output directory\n')
    output.mkdir(parents=True, exist_ok=True)
    derived = args.derived_data or repo / '.build/xcode-derived'
    files = ['Omniscient/src/tools/debug/BlenderReceiverRegressionHarness.swift',
             'Omniscient/src/tools/streaming/ARStreamCoordinator.swift',
             'Omniscient/src/tools/streaming/IntegrationTarget.swift',
             'Omniscient/src/ui/stream/blender/VirtualCameraRemoteView.swift']
    def source_identity():
        return {'source_commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip(),
                'source_sha256': {file: hashlib.sha256((repo / file).read_bytes()).hexdigest() for file in files}}
    evidence = source_identity()
    # Do not request provisioning updates or alter signing material.
    command = ['xcodebuild', '-project', 'Omniscient.xcodeproj', '-scheme', 'Omniscient Diagnostics',
               '-configuration', 'Debug Diagnostics', '-destination', 'generic/platform=iOS',
               '-derivedDataPath', str(derived), 'ARCHS=arm64', 'ONLY_ACTIVE_ARCH=YES', 'build']
    process = subprocess.Popen(command, cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, start_new_session=True)
    try:
        stdout, _ = process.communicate(timeout=1800)
    except (subprocess.TimeoutExpired, KeyboardInterrupt):
        stop_owned(process)
        stdout, _ = process.communicate()
        (output / 'ios-build.log').write_text(redact(stdout))
        raise
    (output / 'ios-build.log').write_text(redact(stdout))
    if process.returncode:
        parser.exit(1, 'Diagnostic build failed; see ios-build.log\n')
    app = derived / 'Build/Products/Debug Diagnostics-iphoneos/Omniscient.app'
    if evidence != source_identity():
        parser.exit(1, 'Receiver sources changed during the build; rebuild in a fresh output directory\n')
    info = plistlib.loads((app / 'Info.plist').read_bytes())
    evidence.update(configuration='Debug Diagnostics', app=str(app.resolve()),
                    executable_sha256=hashlib.sha256((app / info['CFBundleExecutable']).read_bytes()).hexdigest())
    (output / 'ios-build.json').write_text(json.dumps(evidence, indent=2) + '\n')
    print(f'Diagnostic app: {app.resolve()}')


if __name__ == '__main__':
    main()
