import { json } from '@sveltejs/kit';
import { jsonBody, requireMember } from '$lib/server/member.js';
import { nameError, nameFrom, nameState, renameAccount, renameDevice } from '$lib/server/own-names.js';
import type { RequestHandler } from './$types';

// The caller's own names, from BigLace (see $lib/server/own-names.ts).
//
// GET  /api/me/name?account=<raw> | ?device=<raw> → { name, state }
//      name: what `raw` becomes ("Dimas" → "dimas"), null when unusable;
//      state: free | yours | taken | invalid
// POST /api/me/name { account } | { device } → { name }

export const GET: RequestHandler = async ({ request, url, getClientAddress }) => {
	const me = await requireMember(request, getClientAddress);
	if (me instanceof Response) return me;
	const kind = url.searchParams.has('account') ? 'account' : url.searchParams.has('device') ? 'device' : null;
	if (!kind) return json({ error: 'invalid_request' }, { status: 400 });
	const name = nameFrom(url.searchParams.get(kind));
	if (!name) return json({ name: null, state: 'invalid' });
	try {
		return json({ name, state: await nameState(kind, name, me) });
	} catch (e) {
		return nameError(e);
	}
};

export const POST: RequestHandler = async ({ request, getClientAddress }) => {
	const me = await requireMember(request, getClientAddress);
	if (me instanceof Response) return me;
	const body = jsonBody<{ account?: unknown; device?: unknown }>(me.body);
	if (!body || (body.account === undefined) === (body.device === undefined)) {
		return json({ error: 'invalid_request' }, { status: 400 });
	}
	try {
		const name = body.account !== undefined ? await renameAccount(me, body.account) : await renameDevice(me, body.device);
		return json({ name });
	} catch (e) {
		return nameError(e);
	}
};
