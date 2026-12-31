import { SDK_VERSION } from '../telemetry/version';

/** The User-Agent of a bare HttpClient or APIKeyAuth, and of every class up to 0.4.0. */
export const PACKAGE_USER_AGENT = '@future-agi/sdk';

/**
 * User-Agent sent by the hand-written platform SDK modules. The platform reads its first word; the package name after it
 * is for the network rules and log filters of 0.4.0.
 *
 * Kept separate from the shared HttpClient/APIKeyAuth base so bare base
 * instances do not claim the hand-written surface.
 */
export function handwrittenUserAgent(): string {
    return `futureagi-typescript-handwritten/${SDK_VERSION} ${PACKAGE_USER_AGENT}`;
}
