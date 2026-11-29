import { json } from '@sveltejs/kit';
import { requireMember } from '$lib/server/member.js';
import { endSupport } from '$lib/server/support-store.js';
import type { RequestHandler } from './$types';

// DELETE /api/me/support/<id> → end a support access now, as its helper or its guest.
export const DELETE: RequestHandler = async ({ request, getClientAddress, params }) => {
	const me = await requireMember(request, getClientAddress);
	if (me instanceof Response) return me;
	try {
		if (!(await endSupport(params.id, me.user))) return json({ error: 'not_found' }, { status: 404 });
	} catch (e) {
		console.error('[bigscale] support: could not end', params.id, (e as Error).message);
		return json({ error: 'server_error' }, { status: 502 });
	}
	return json({ ok: true });
};
