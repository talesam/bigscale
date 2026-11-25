import crypto from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import type { AclRule } from '$lib/acl.js';
import type { Device } from '$lib/types.js';
import { ADMIN_DATA_DIR } from './config.js';
import { bsJson } from './bigscale-server.js';
import { readPolicy, withPolicyLock, writePolicy } from './policy-groups.js';

// Support access: a member invites someone to help them once. The helper's
// inviting device reaches the guest's devices for a while; the guest reaches
// none of the helper's, and BigLace hides that one device from the guest. Two
// ACL rules per grant: the device's addresses to the guest's account, and the
// guest back to that device's BigLace agent alone (so the guest can answer in
// chat; screen and files still ask the helper). Both go when the time is up or
// either side ends it.

const STORE_PATH = resolve(ADMIN_DATA_DIR, 'support.json');

/** Lengths a support invite may grant, in hours (1 h, 1 day, 1 week). */
export const SUPPORT_HOURS = [1, 24, 168] as const;
const HOUR_MS = 60 * 60 * 1000;
// Ended grants stay listed this long, so both sides see what happened.
const KEEP_ENDED_MS = 7 * 24 * HOUR_MS;

export interface SupportGrant {
	id: string;
	/** Account of the person helping, and the one device of theirs that reaches the guest. */
	helper: string;
	helperDevice: string;
	helperIps: string[];
	/** Account being helped: all of its devices are reachable. */
	guest: string;
	createdAt: string;
	endsAt: string;
	/** Set once the rule is gone: the time was up, or someone ended it. */
	endedAt?: string;
}

let cache: SupportGrant[] | null = null;
let timer: ReturnType<typeof setTimeout> | null = null;

function load(): SupportGrant[] {
	if (cache) return cache;
	try {
		const parsed = JSON.parse(readFileSync(STORE_PATH, 'utf-8')) as unknown;
		cache = Array.isArray(parsed) ? (parsed as SupportGrant[]) : [];
	} catch {
		cache = [];
	}
	return cache;
}

function persist(list: SupportGrant[]): void {
	const dir = dirname(STORE_PATH);
	if (!existsSync(dir)) mkdirSync(dir, { recursive: true });
	const tmp = `${STORE_PATH}.tmp`;
	writeFileSync(tmp, JSON.stringify(list, null, '\t'), { encoding: 'utf-8', mode: 0o600 });
	renameSync(tmp, STORE_PATH);
	cache = list;
}

/** BigLace's agent port on every device (see device-auth.ts AGENT_PORT). */
const AGENT_PORT = 41980;

/** The helper's device reaching the guest, and the guest answering that device's agent. */
function rulesOf(g: SupportGrant): AclRule[] {
	const reach: AclRule = { action: 'accept', src: [...g.helperIps].sort(), dst: [`${g.guest}@:*`] };
	// IPv4 only: an IPv6 destination needs brackets the policy parser may not take.
	const v4 = g.helperIps.filter((ip) => !ip.includes(':')).sort();
	if (!v4.length) return [reach];
	return [reach, { action: 'accept', src: [`${g.guest}@`], dst: v4.map((ip) => `${ip}:${AGENT_PORT}`) }];
}

function sameList(a: string[], b: string[]): boolean {
	const x = [...a].sort();
	const y = [...b].sort();
	return x.length === y.length && x.every((v, i) => v === y[i]);
}

function sameRule(r: AclRule, want: AclRule): boolean {
	return r.action === 'accept' && !r._extra && sameList(r.src, want.src) && sameList(r.dst, want.dst);
}

/** Addresses of the device `nodeId`, for the rule's source. */
async function addressesOf(nodeId: string): Promise<string[]> {
	const { node } = await bsJson<{ node?: Device }>('GET', `node/${nodeId}`);
	const ips = node?.ipAddresses ?? [];
	if (!ips.length) throw new Error(`device ${nodeId} has no address`);
	return ips;
}

/**
 * Let the device `nodeId` of `helper` reach every device of `guest` for
 * `hours`. A grant already open between them is extended instead. Returns an
 * undo function for rolling back a failed redeem.
 */
export async function grantSupport(helper: string, helperDevice: string, nodeId: string, guest: string, hours: number): Promise<{ grant: SupportGrant; undo: () => Promise<void> }> {
	const helperIps = await addressesOf(nodeId);
	return withPolicyLock(async () => {
		const now = Date.now();
		const endsAt = new Date(now + hours * HOUR_MS).toISOString();
		const list = load();
		const open = list.find((g) => !g.endedAt && g.helper === helper && g.guest === guest && sameRule(rulesOf(g)[0], rulesOf({ ...g, helperIps })[0]));
		if (open) {
			const before = open.endsAt;
			if (endsAt > open.endsAt) open.endsAt = endsAt;
			persist(list);
			schedule();
			return {
				grant: open,
				undo: async () => {
					open.endsAt = before;
					persist(load());
					schedule();
				}
			};
		}
		const grant: SupportGrant = {
			id: crypto.randomBytes(8).toString('hex'),
			helper,
			helperDevice,
			helperIps,
			guest,
			createdAt: new Date(now).toISOString(),
			endsAt
		};
		const { policy, empty } = await readPolicy();
		// An open network already lets everyone reach everyone: no rule to write.
		const missing = empty ? [] : rulesOf(grant).filter((want) => !policy.acls.some((r) => sameRule(r, want)));
		if (missing.length) {
			policy.acls.push(...missing);
			await writePolicy(policy);
		}
		persist([...list, grant]);
		schedule();
		return {
			grant,
			undo: async () => {
				await endSupport(grant.id);
			}
		};
	});
}

/** Remove the rules of `grant` (under the policy lock) and mark it ended. */
async function close(grant: SupportGrant): Promise<void> {
	const { policy, empty } = await readPolicy();
	// Another open grant with the same rule keeps it.
	const others = load()
		.filter((g) => g !== grant && !g.endedAt)
		.flatMap(rulesOf);
	const gone = rulesOf(grant).filter((rule) => !others.some((o) => sameRule(o, rule)));
	if (!empty && gone.length) {
		const kept = policy.acls.filter((r) => !gone.some((rule) => sameRule(r, rule)));
		if (kept.length !== policy.acls.length) {
			policy.acls = kept;
			await writePolicy(policy);
		}
	}
	grant.endedAt = new Date().toISOString();
	persist(load());
}

/**
 * End grant `id` now. With `by`, only when that account is its helper or its
 * guest. Returns false when there was nothing of theirs to end.
 */
export function endSupport(id: string, by?: string): Promise<boolean> {
	return withPolicyLock(async () => {
		const grant = load().find((g) => g.id === id && !g.endedAt);
		if (!grant || (by !== undefined && grant.helper !== by && grant.guest !== by)) return false;
		await close(grant);
		schedule();
		return true;
	});
}

/** End every grant `user` is part of (the account was deleted). */
export function endSupportOf(user: string): Promise<void> {
	return withPolicyLock(async () => {
		for (const g of load().filter((g) => !g.endedAt && (g.helper === user || g.guest === user))) await close(g);
		schedule();
	});
}

/** End the grants whose time is up. */
function endOverdue(): Promise<void> {
	return withPolicyLock(async () => {
		const now = Date.now();
		for (const g of load().filter((g) => !g.endedAt && Date.parse(g.endsAt) <= now)) await close(g);
		const kept = load().filter((g) => !g.endedAt || now - Date.parse(g.endedAt) < KEEP_ENDED_MS);
		if (kept.length !== load().length) persist(kept);
	});
}

/** Wake up when the next grant is due, and only then. */
function schedule(): void {
	if (timer) clearTimeout(timer);
	timer = null;
	const next = Math.min(
		...load()
			.filter((g) => !g.endedAt)
			.map((g) => Date.parse(g.endsAt))
	);
	if (!Number.isFinite(next)) return;
	// setTimeout's limit is about 24.8 days; a week fits.
	timer = setTimeout(
		() => {
			timer = null;
			endOverdue()
				.catch((e) => console.error('[bigscale] support: could not end access:', (e as Error).message))
				.finally(schedule);
		},
		Math.max(0, next - Date.now())
	);
	timer.unref();
}

/** At start: end what expired while the panel was down, and wait for the rest. */
export async function startSupportTimer(): Promise<void> {
	await endOverdue();
	schedule();
}

/** Grants `user` gives (helping) and receives (helped by), open and recently ended. */
export function supportOf(user: string): { helping: SupportGrant[]; helpedBy: SupportGrant[] } {
	const list = load();
	return { helping: list.filter((g) => g.helper === user), helpedBy: list.filter((g) => g.guest === user) };
}

/** Account `from` is called `to` now: its grants follow (the rule follows in the policy). */
export function renameUserInSupport(from: string, to: string): void {
	const list = load();
	let changed = false;
	for (const g of list) {
		if (g.helper === from) {
			g.helper = to;
			changed = true;
		}
		if (g.guest === from) {
			g.guest = to;
			changed = true;
		}
	}
	if (changed) persist(list);
}
