import { json } from '@sveltejs/kit';
import { requireMember } from '$lib/server/member.js';
import { supportOf } from '$lib/server/support-store.js';
import type { RequestHandler } from './$types';

// GET /api/me/support → { helping, helped_by }
//
// Support access the caller gives (their device reaches someone's devices)
// and receives (someone's device reaches theirs). BigLace hides a helper's
// device from the person helped and shows them who can access them, until when.
export const GET: RequestHandler = async ({ request, getClientAddress }) => {
	const me = await requireMember(request, getClientAddress);
	if (me instanceof Response) return me;
	const { helping, helpedBy } = supportOf(me.user);
	const view = (g: (typeof helping)[number]) => ({
		id: g.id,
		helper: g.helper,
		helper_device: g.helperDevice,
		helper_ips: g.helperIps,
		guest: g.guest,
		created_at: g.createdAt,
		ends_at: g.endsAt,
		ended_at: g.endedAt ?? null
	});
	return json({ helping: helping.map(view), helped_by: helpedBy.map(view) }, { headers: { 'Cache-Control': 'no-store' } });
};
