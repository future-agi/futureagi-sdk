import { readFileSync } from 'fs';
import { join } from 'path';

describe('TypeScript workspace packaging invariants', () => {
    const workspaceRoot = join(__dirname, '..', '..', '..');

    test('typescript/package.json workspace root is marked private', () => {
        const rootManifest = JSON.parse(
            readFileSync(join(workspaceRoot, 'package.json'), 'utf8')
        );
        expect(rootManifest.private).toBe(true);
    });

    test('publishable @future-agi/sdk package has no workspace:* dependencies', () => {
        const sdkManifest = JSON.parse(
            readFileSync(join(workspaceRoot, 'futureagi', 'package.json'), 'utf8')
        );
        expect(sdkManifest.name).toBe('@future-agi/sdk');
        expect(sdkManifest.private).not.toBe(true);

        for (const section of ['dependencies', 'peerDependencies', 'optionalDependencies'] as const) {
            const deps = sdkManifest[section] ?? {};
            for (const [pkg, version] of Object.entries(deps)) {
                expect(String(version)).not.toMatch(/^workspace:/);
                expect(pkg).not.toBe('futureagi-sdk');
            }
        }
    });
});
