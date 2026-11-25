import { building } from '$app/environment';
import { ensurePanelReachable } from '$lib/server/policy-groups.js';
import { SWEEP_EVERY_MS, sweepOrphans, sweepStaleDevices } from '$lib/server/accounts.js';
import { startSupportTimer } from '$lib/server/support-store.js';

// On start, make sure devices can reach the panel's peer-facing API over the
// tailnet (see ensurePanelReachable). The engine may still be booting, so
// retry for a while; failures only cost the BigLace "invite" and "SSH user"
// features until the next start, never the admin panel.
const RETRY_MS = 15_000;
const MAX_TRIES = 40;

async function panelRule(attempt = 1): Promise<void> {
	try {
		if (await ensurePanelReachable()) console.log('[bigscale] policy: panel API reachable (port 3000), everyone reaches their own devices');
	} catch (e) {
		if (attempt >= MAX_TRIES) {
			console.error('[bigscale] policy: could not add the panel rule:', (e as Error).message);
			return;
		}
		setTimeout(() => void panelRule(attempt + 1), RETRY_MS);
	}
}

// Not while `vite build` analyses the app: no engine there, and the retry
// timer would keep the build process alive.
if (!building) void panelRule();

// Support access ends on time even across restarts; the engine may still be
// booting, so the first try waits like the sweep below.
if (!building) {
	setTimeout(() => {
		startSupportTimer().catch((e) => console.error('[bigscale] support:', (e as Error).message));
	}, 30_000);
}

// Free the names of devices unused for 90 days and of invite-made accounts
// left without devices (see $lib/server/accounts.ts). Hourly; the first run
// waits for the engine.
async function sweep(): Promise<void> {
	try {
		const gone = await sweepStaleDevices();
		if (gone) console.log(`[bigscale] devices: removed ${gone} device(s) unused for 90 days`);
		const n = await sweepOrphans();
		if (n) console.log(`[bigscale] accounts: removed ${n} account(s) with no devices`);
	} catch (e) {
		console.error('[bigscale] accounts sweep:', (e as Error).message);
	}
}
if (!building) {
	setTimeout(() => void sweep(), 120_000);
	setInterval(() => void sweep(), SWEEP_EVERY_MS).unref();
}
