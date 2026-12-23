#!/usr/bin/env bash
# Usage: tools/release/build-maam-sdk.sh /absolute/path/to/new-sdk
# Build with the same Xcode as the consumer (binary Swift modules). Include
# SDK/include in SWIFT_INCLUDE_PATHS and SDK/Frameworks in framework/library
# search paths. Embed Frameworks, PlugIns and Licenses, not include.
set -euo pipefail

if [[ $# != 1 || $1 != /* ]]; then
  echo "Usage: $0 /absolute/path/to/new-sdk" >&2
  exit 2
fi
cd "$(dirname "$0")/../.."

python3 - "$1" <<'PY'
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile

root = Path.cwd()
firefox = root / 'engine/firefox'
dist = firefox / 'obj-aarch64-apple-ios/dist'
bin_dir = dist / 'bin'
theme = firefox / 'toolkit/mozapps/extensions/default-theme'
out = Path(sys.argv[1])
helper_name = 'Reynard Helper'  # NSExtensionUtils.mm locates this exact .appex
helper_id = 'com.ldjx.accountmanager.Helper'


def require(condition, reason):
    if not condition:
        sys.exit(f'MAAM SDK: {reason}')


def output(*args):
    return subprocess.check_output(args, text=True).strip()


require(not out.is_symlink() and (not out.exists() or (out.is_dir() and not any(out.iterdir()))),
        f'expected a new or empty directory: {out}')
for path in [bin_dir / 'XUL', dist / 'include/mozilla-config.h', theme / 'manifest.json']:
    require(path.is_file(), f'missing {path}; build or restore the patched iOS Gecko dist first')
for tool in ['xcodebuild', 'xcrun']:
    require(shutil.which(tool), f'{tool} is required (macOS with Xcode)')


def build(work, sdk):
    # Work against an isolated project, not the checkout. The helper target
    # depends on GeckoView; selecting it does not build Reynard or OpenIn.
    browser = work / 'browser'
    for folder in ['Reynard.xcodeproj', 'Configuration', 'GeckoView', 'Helper']:
        # Use the system NSExtensionMain, without Reynard's NSXPCDecoder hook.
        shutil.copytree(root / 'browser' / folder, browser / folder,
                        ignore=shutil.ignore_patterns('main.m', 'xcuserdata'))
    # The checkout's Helper/main.m installs Reynard's NSXPCDecoder hook and is
    # deliberately excluded above.  The synchronized Xcode group still lists
    # that source, so provide a clean extension entry point in the isolated
    # build tree instead of leaving Xcode with a missing build input.
    (browser / 'Helper' / 'main.m').write_text('''#import <Foundation/Foundation.h>

int main(int argc, char *argv[]) {
    return NSExtensionMain(argc, argv);
}
''')
    for folder in ['Reynard', 'Extensions']:
        (browser / folder).mkdir()
    # Xcode's synchronized groups use inverse membership for Helper.swift.
    # Keep a normal system extension entry point; no alternate main or hooks.

    # A bridging header from the browser checkout is not a distributable
    # dependency. Give Swift a relocatable Clang module with only these APIs.
    include = sdk / 'include'
    shutil.copytree(dist / 'include/GeckoView', include / 'GeckoView')
    headers = ['GeckoView/GeckoViewSwiftSupport.h', 'GeckoView/IOSBootstrap.h']
    for header in ['Helper/ExtensionBridge.h', 'GeckoView/Runtime/GeckoRuntimeBridge.h',
                   'GeckoView/Support/WebRequestErrorBridge.h']:
        shutil.copy2(browser / header, include)
        headers.append(Path(header).name)
    (include / 'MAAMGeckoNative.h').write_text(''.join(f'#import "{h}"\n' for h in headers))
    (include / 'module.modulemap').write_text(
        'module MAAMGeckoNative { header "MAAMGeckoNative.h" export * }\n')
    for source in browser.rglob('*.swift'):
        source.write_text('import MAAMGeckoNative\n' + source.read_text())

    products = work / 'products'
    subprocess.run([
        'xcodebuild', '-project', browser / 'Reynard.xcodeproj', '-target', 'GeckoView',
        '-target', helper_name,
        '-configuration', 'Release', '-sdk', 'iphoneos', '-arch', 'arm64',
        f'CONFIGURATION_BUILD_DIR={products}', f'OBJROOT={work}/obj', f'SYMROOT={work}/sym',
        f'GECKO_DIST={dist}', f'SWIFT_INCLUDE_PATHS="{include}"', 'SWIFT_OBJC_BRIDGING_HEADER=',
        'USE_HEADERMAP=YES',
        'CODE_SIGNING_ALLOWED=NO', 'CODE_SIGNING_REQUIRED=NO', 'CODE_SIGN_IDENTITY=',
        'CODE_SIGN_ENTITLEMENTS=', 'DEVELOPMENT_TEAM=', 'CURRENT_BUILD=1',
        'IPHONEOS_DEPLOYMENT_TARGET=16.0', 'build',
    ], check=True)

    frameworks = sdk / 'Frameworks'
    framework = frameworks / 'GeckoView.framework'
    helper = sdk / 'PlugIns' / f'{helper_name}.appex'
    shutil.copytree(products / framework.name, framework)
    shutil.copytree(products / helper.name, helper)
    info_path = helper / 'Info.plist'
    info = plistlib.loads(info_path.read_bytes())
    require(info['NSExtension']['NSExtensionPrincipalClass'] == 'ReynardHelperMain',
            'unexpected helper entry point')
    info['CFBundleIdentifier'] = helper_id
    # The host packaging step must also match both version keys to the app.
    info_path.write_bytes(plistlib.dumps(info, fmt=plistlib.FMT_BINARY))

    # Match browser/Scripts/AddGecko.sh, dereferencing dist symlinks, but
    # leave signing to the final host. The nested Frameworks contains data.
    resources = framework / 'Frameworks'
    shutil.copytree(bin_dir, resources, dirs_exist_ok=True, ignore=shutil.ignore_patterns(
        'XUL', '*.dylib', 'Test*', 'test_*', '*_unittest'))
    shutil.copytree(theme, resources / 'default-theme', dirs_exist_ok=True)
    manifest = resources / 'chrome.manifest'
    registration = 'resource default-theme file:default-theme/'
    text = manifest.read_text() if manifest.exists() else ''
    if registration not in text.splitlines():
        manifest.write_text(text.rstrip('\n') + '\n' + registration + '\n')
    for binary in [bin_dir / 'XUL', *bin_dir.glob('*.dylib')]:
        shutil.copy2(binary, frameworks)

    helper_bin = helper / info['CFBundleExecutable']
    for binary in [helper_bin, framework / 'GeckoView', frameworks / 'XUL', *frameworks.glob('*.dylib')]:
        subprocess.run(['xcrun', 'lipo', '-verify_arch', 'arm64', binary], check=True)
    require('@executable_path/../../Frameworks ' in output('xcrun', 'otool', '-l', helper_bin),
            'helper lacks containing app Frameworks runpath')
    require('@rpath/GeckoView.framework/GeckoView' in output('xcrun', 'otool', '-L', helper_bin),
            'helper does not link the expected GeckoView framework')
    require('_GeckoViewRunHost' in output('xcrun', 'nm', '-gU', framework / 'GeckoView'),
            'framework does not export the hosted Tauri entry point')
    require(any((framework / 'Modules/GeckoView.swiftmodule').glob('arm64*.swiftmodule')),
            'missing arm64 Swift module')

    notices = sdk / 'Licenses'
    notices.mkdir()
    for name in ['LICENSE', 'LICENSE.firefox']:
        shutil.copy2(root / name, notices)
    for name in ['LICENSE', 'toolkit/content/license.html']:
        if (firefox / name).is_file():
            shutil.copy2(firefox / name, notices / ('Firefox-' + Path(name).name))
    revision = output('git', 'rev-parse', 'HEAD')
    firefox_rev = output('git', 'rev-parse', 'HEAD:engine/firefox')
    (notices / 'SOURCES.txt').write_text(
        'Reynard (Minh Ton and contributors), modified for MAAM (GPLv3); Firefox patches (MPL 2.0):\n'
        f'https://github.com/IVESHOWARD/reynard-browser/tree/{revision}\n'
        f'Firefox: https://github.com/mozilla-firefox/firefox/tree/{firefox_rev}\n'
        'Build: tools/development/{update-gecko,apply-patches,build-gecko}.sh, then '
        'tools/release/build-maam-sdk.sh.\n' + output('xcodebuild', '-version') + '\n')


out.parent.mkdir(parents=True, exist_ok=True)
with tempfile.TemporaryDirectory(prefix='.maam-build-', dir=out.parent) as tmp:
    work = Path(tmp)
    sdk = work / 'sdk'
    build(work, sdk)
    # Verify a separate Swift consumer after relocating the SDK.
    relocated = work / 'consumer-sdk'
    sdk.rename(relocated)
    probe = work / 'Smoke.swift'
    probe.write_text('''import GeckoView
@MainActor func probe(_ session: GeckoSession) async throws {
    _ = try await session.evaluateJavaScript("1")
    try await GeckoStorageController.clearData(forSessionContextId: "probe")
}
''')
    subprocess.run(['xcrun', '--sdk', 'iphoneos', 'swiftc', '-typecheck', '-target', 'arm64-apple-ios16.0',
                    '-sdk', output('xcrun', '--sdk', 'iphoneos', '--show-sdk-path'),
                    '-F', relocated / 'Frameworks', '-I', relocated / 'include', probe], check=True)
    relocated.rename(out)
print(f'Unsigned arm64 MAAM Gecko SDK: {out}')
PY
