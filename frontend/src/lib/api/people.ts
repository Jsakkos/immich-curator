import type {
	PeoplePickerResponse,
	PeoplePreviewResponse,
	PeopleSpec
} from './types';

// All requests share session-cookie auth (set on first launch); fetch
// includes credentials by default in same-origin mode, which is what we
// want when SvelteKit serves under the same origin as FastAPI.

const BASE = '/api/v1';

async function jsonFetch<T>(url: string, init?: RequestInit): Promise<T> {
	const res = await fetch(url, {
		...init,
		headers: {
			'Content-Type': 'application/json',
			...(init?.headers ?? {})
		}
	});
	if (!res.ok) {
		const body = await res.text();
		throw new ApiError(res.status, body || res.statusText);
	}
	return res.json() as Promise<T>;
}

export class ApiError extends Error {
	constructor(public status: number, message: string) {
		super(message);
	}
}

export async function listPeople(opts: {
	includeUnnamed?: boolean;
	search?: string;
	sort?: 'count' | 'name' | 'recent';
} = {}): Promise<PeoplePickerResponse> {
	const params = new URLSearchParams();
	if (opts.includeUnnamed) params.set('include_unnamed', 'true');
	if (opts.search) params.set('search', opts.search);
	if (opts.sort) params.set('sort', opts.sort);
	const qs = params.toString();
	return jsonFetch(`${BASE}/people${qs ? `?${qs}` : ''}`);
}

export async function previewPeople(spec: PeopleSpec): Promise<PeoplePreviewResponse> {
	return jsonFetch(`${BASE}/people/preview`, {
		method: 'POST',
		body: JSON.stringify(spec)
	});
}

export async function createPeopleRun(args: {
	spec: PeopleSpec;
	intent: string | null;
	narrative: boolean;
	cost_ceiling_cents: number;
}): Promise<{ run_id: number; candidate_count: number; estimated_cost_cents: number }> {
	return jsonFetch(`${BASE}/runs/people`, {
		method: 'POST',
		body: JSON.stringify(args)
	});
}
