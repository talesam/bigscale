import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { json } from '@sveltejs/kit';
import { renameAccountRecord } from './account-store.js';
import type { Device } from '$lib/types.js';
import { allNodes, deleteNode } from './accounts.js';
import { renameAvatar } from './avatars.js';
import { bs, restartEngine } from './bigscale-server.js';
import { ADMIN_DATA_DIR } from './config.js';
import { userExists, userNameFrom } from './enroll.js';
import { renameUserInRequests } from './group-requests.js';
import { renameUserInInvites } from './invite-store.js';
import { renameUserInSupport } from './support-store.js';
import type { Caller } from './member.js';
import { renameOwner } from './member-groups.js';
import { referencedUsers, renameUserInPolicy, withPolicyLock } from './policy-groups.js';
import { dropSessionsOf } from './session.js';
import { forgetCachedNodes } from './tailnet-auth.js';

// People choosing their own names from BigLace: their account (how everyone
// sees them in chats) and their device's name on the network. A name is
// free when nobody holds it; a taken one is refused, never adjusted.
//
// An account's old name stays its own: everyone's BigLace moves the
// conversations over from it (see `renames`), and until each has, a stranger
// taking the name would land in them.

const STORE_PATH = resolve(ADMIN_DATA_DIR, 'account-renames.json');
const KEEP = 500;
const RENAME_COOLDOWN_MS = 60_000;

interface Rename {
	from: string;
	to: string;
	/** Engine user id of the account renamed. */
	userId: string;
	at: string;
}

let cache: Rename[] | null = null;

function load(): Rename[] {
	if (cache) return cache;
	try {
		const parsed = JSON.parse(readFileSync(STORE_PATH, 'utf-8')) as unknown;
		cache = Array.isArray(parsed) ? (parsed as Rename[]) : [];
	} catch {
		cache = [];
	}
	return cache;
}

function persist(list: Rename[]): void {
	cache = list;
	const dir = dirname(STORE_PATH);
	if (!existsSync(dir)) mkdirSync(dir, { recursive: true });
	const tmp = `${STORE_PATH}.tmp`;
	writeFileSync(tmp, JSON.stringify(list, null, '\t'), { encoding: 'utf-8', mode: 0o600 });
	renameSync(tmp, STORE_PATH);
}

/** Account renames, oldest first: BigLace moves each conversation along. */
export function renames(): { from: string; to: string }[] {
	return load().map(({ from, to }) => ({ from, to }));
}

/** The name account `name` goes by now, following its renames in order. */
export function currentName(name: string): string {
	let now = name;
	for (const r of load()) if (r.from === now) now = r.to;
	return now;
}

export type NameState = 'free' | 'yours' | 'taken' | 'invalid';

export type NameError = 'invalid_name' | 'name_taken' | 'same_name' | 'too_soon';

export class NameFailure extends Error {
	constructor(public code: NameError) {
		super(code);
	}
}

/** `raw` as a name ("Dimas Lima" → "dimas-lima"), or null. */
export function nameFrom(raw: unknown): string | null {
	return typeof raw === 'string' ? userNameFrom(raw) : null;
}

async function accountState(name: string, caller: Caller): Promise<NameState> {
	if (name === caller.user) return 'yours';
	if (await userExists(name)) return 'taken';
	// A name the policy mentions grants what those rules allow.
	if ((await referencedUsers()).has(name)) return 'taken';
	const held = load().findLast((r) => r.from === name);
	return held && held.userId !== caller.userId ? 'taken' : 'free';
}

/** Who holds device name `name`: none, the caller's device, or another. */
async function deviceHolder(name: string): Promise<Device | undefined> {
	return (await allNodes()).find((n) => (n.givenName || n.name) === name);
}

/** An offline device of the caller's own account gives its name back to them. */
function reclaimable(holder: Device, caller: Caller): boolean {
	return String(holder.user?.id) === caller.userId && !holder.online;
}

async function deviceState(name: string, caller: Caller): Promise<NameState> {
	const holder = await deviceHolder(name);
	if (!holder) return 'free';
	if (String(holder.id) === caller.nodeId) return 'yours';
	return reclaimable(holder, caller) ? 'free' : 'taken';
}

/** Whether `name` could be the caller's account (`account`) or device name. */
export function nameState(kind: 'account' | 'device', name: string, caller: Caller): Promise<NameState> {
	return kind === 'account' ? accountState(name, caller) : deviceState(name, caller);
}

/**
 * The caller's account takes the name `raw`: the engine renames it, the
 * policy and the panel's own records follow. Returns the new name.
 */
export function renameAccount(caller: Caller, raw: unknown): Promise<string> {
	return withPolicyLock(async () => {
		const to = nameFrom(raw);
		if (!to) throw new NameFailure('invalid_name');
		const from = caller.user;
		const state = await accountState(to, caller);
		if (state === 'yours') throw new NameFailure('same_name');
		if (state !== 'free') throw new NameFailure('name_taken');
		const last = load().findLast((r) => r.userId === caller.userId);
		if (last && Date.now() - Date.parse(last.at) < RENAME_COOLDOWN_MS) throw new NameFailure('too_soon');
		const res = await bs('POST', `user/${caller.userId}/rename/${to}`);
		if (!res.ok) throw new Error(`rename user ${from} (HTTP ${res.status}): ${await res.text()}`);
		try {
			await renameUserInPolicy(from, to);
		} catch (e) {
			// Without the policy the account would lose its groups: undo.
			await bs('POST', `user/${caller.userId}/rename/${from}`);
			throw e;
		}
		renameOwner(from, to);
		renameUserInInvites(from, to);
		renameUserInSupport(from, to);
		renameUserInRequests(from, to);
		renameAvatar(from, to);
		renameAccountRecord(from, to);
		dropSessionsOf(from);
		persist([...load(), { from, to, userId: caller.userId, at: new Date().toISOString() }].slice(-KEEP));
		console.log(`[bigscale] accounts: ${from} renamed to ${to}`);
		// Its devices show the new name only once the engine reads accounts again.
		await restartEngine();
		forgetCachedNodes();
		return to;
	});
}

/**
 * The caller's device takes the name `raw` on the network; an offline device
 * of theirs holding it is removed first. Returns the name.
 */
export async function renameDevice(caller: Caller, raw: unknown): Promise<string> {
	const to = nameFrom(raw);
	if (!to) throw new NameFailure('invalid_name');
	const holder = await deviceHolder(to);
	if (holder && String(holder.id) === caller.nodeId) throw new NameFailure('same_name');
	if (holder && !reclaimable(holder, caller)) throw new NameFailure('name_taken');
	// The engine keeps device names unique: our old device goes first.
	if (holder) await deleteNode(holder.id);
	const res = await bs('POST', `node/${caller.nodeId}/rename/${to}`);
	if (!res.ok) throw new Error(`rename node ${caller.nodeId} (HTTP ${res.status}): ${await res.text()}`);
	return to;
}

const STATUS: Record<NameError, number> = {
	invalid_name: 400,
	name_taken: 409,
	same_name: 409,
	too_soon: 429
};

/** HTTP response for a failed rename. */
export function nameError(e: unknown): Response {
	if (e instanceof NameFailure) return json({ error: e.code }, { status: STATUS[e.code] });
	console.error('[bigscale] names:', (e as Error).message);
	return json({ error: 'server_error' }, { status: 502 });
}
