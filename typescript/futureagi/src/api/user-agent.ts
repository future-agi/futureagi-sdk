import { SDK_VERSION } from '../telemetry/version';

/**
 * User-Agent token sent by the hand-written platform SDK modules.
 *
 * Kept separate from the shared HttpClient/APIKeyAuth base so bare base
 * instances do not claim the hand-written surface.
 */
export function handwrittenUserAgent(): string {
    return `futureagi-typescript-handwritten/${SDK_VERSION}`;
}
