import { readFileSync } from 'node:fs';
import { BIGSCALE_SERVER_URL, BIGSCALE_API_KEY } from './config.js';

export async function bs(
	method: string,
	path: string,
	body?: unknown,
	query?: Record<string, string>
): Promise<Response> {
	if (!BIGSCALE_SERVER_URL) {
		throw new Error('BIGSCALE_SERVER_URL is not configured — set the environment variable before starting the panel.');
	}
	if (!BIGSCALE_API_KEY) {
		throw new Error('BIGSCALE_API_KEY is not configured — it is generated automatically by the entrypoint on first start.');
	}
	const url = new URL(`${BIGSCALE_SERVER_URL}/api/v1/${path}`);
	if (query) {
		for (const [k, v] of Object.entries(query)) url.searchParams.set(k, v);
	}
	const res = await fetch(url.toString(), {
		method,
		headers: {
			Authorization: `Bearer ${BIGSCALE_API_KEY}`,
			'Content-Type': 'application/json',
			Accept: 'application/json'
		},
		body: body !== undefined ? JSON.stringify(body) : undefined
	});
	return res;
}

export async function bsJson<T = unknown>(
	method: string,
	path: string,
	body?: unknown,
	query?: Record<string, string>
): Promise<T> {
	const res = await bs(method, path, body, query);
	return res.json() as Promise<T>;
}

const ENTRYPOINT_PID = '/var/run/bigscale/entrypoint.pid';
const RESTART_WAIT_MS = 60_000;

/**
 * Restart the engine and wait until it answers again. It reads accounts into
 * memory at start and keeps them there: a renamed account shows its old name
 * on its devices until then. The container's entrypoint does the restart
 * (SIGUSR1, see scripts/entrypoint.sh), so the panel and the tailnet stay up.
 */
export async function restartEngine(): Promise<void> {
	const pid = Number.parseInt(readFileSync(ENTRYPOINT_PID, 'utf-8'), 10);
	if (!Number.isInteger(pid) || pid < 2) throw new Error(`no entrypoint pid in ${ENTRYPOINT_PID}`);
	process.kill(pid, 'SIGUSR1');
	const pause = (ms: number) => new Promise((r) => setTimeout(r, ms));
	// The entrypoint handles the signal between its two-second checks.
	await pause(3_000);
	const deadline = Date.now() + RESTART_WAIT_MS;
	while (Date.now() < deadline) {
		const up = await bs('GET', 'user').then((r) => r.ok, () => false);
		if (up) return;
		await pause(1_000);
	}
	throw new Error('engine did not come back after the restart');
}
