// Settings/config API helper. Mirrors the runs.ts pattern: local
// jsonFetch + ApiError reused from people.ts. Backend types live in
// backend/app/routers/config.py.
import { ApiError } from './people';

const BASE = '/api/v1/config';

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
	// 204 No Content from POST /anthropic and POST /immich. Skip JSON
	// parsing — the response body is empty and JSON.parse('') throws.
	if (res.status === 204) return undefined as unknown as T;
	return res.json() as Promise<T>;
}

// Mirrors backend/app/routers/config.py ConfigStatus.
export interface ConfigStatus {
	immich_url: string;
	immich_key_present: boolean;
	anthropic_key_present: boolean;
	source: 'keyring' | 'env';
}

// Per-side test result. ``error`` is null on the happy path; on failure
// it carries a short user-meaningful string ("401 — Anthropic rejected
// the key", "no Immich URL/key configured", etc.).
export interface SideResult {
	ok: boolean;
	error: string | null;
}

export interface ImmichSideResult extends SideResult {
	version: string | null;
}

export interface TestResult {
	anthropic: SideResult;
	immich: ImmichSideResult;
}

// SPEC §13 disclosure. ``available`` is false before any run has
// produced a PromptLog row; the settings page renders a placeholder
// in that case rather than an empty <pre>.
export interface PromptDisclosure {
	available: boolean;
	stage: string | null;
	prompt_version: number | null;
	system_text: string | null;
	user_text_preview: string | null;
	created_at: string | null;
}

export async function getConfig(): Promise<ConfigStatus> {
	return jsonFetch(BASE);
}

export async function setAnthropic(api_key: string): Promise<void> {
	await jsonFetch(`${BASE}/anthropic`, {
		method: 'POST',
		body: JSON.stringify({ api_key })
	});
}

export async function setImmich(url: string, api_key: string): Promise<void> {
	await jsonFetch(`${BASE}/immich`, {
		method: 'POST',
		body: JSON.stringify({ url, api_key })
	});
}

export async function testConnection(): Promise<TestResult> {
	return jsonFetch(`${BASE}/test`, { method: 'POST' });
}

export async function getPromptDisclosure(): Promise<PromptDisclosure> {
	return jsonFetch(`${BASE}/disclosure`);
}
