import type {
	CallUsageOut,
	CommitResponse,
	JudgmentOut,
	ProgressEvent,
	RunDetail,
	UserOverride
} from './types';
import { ApiError } from './people';

const BASE = '/api/v1';

// Local copy of the JSON-fetch helper to avoid the people.ts dependency
// growing into a "shared http" entry point. If a third caller appears,
// extract this and ApiError into ./_http.ts.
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

export async function getRun(id: number): Promise<RunDetail> {
	return jsonFetch(`${BASE}/runs/${id}`);
}

export async function getRunUsage(id: number): Promise<CallUsageOut[]> {
	return jsonFetch(`${BASE}/runs/${id}/usage`);
}

export async function patchJudgment(
	runId: number,
	assetId: string,
	override: UserOverride
): Promise<JudgmentOut> {
	return jsonFetch(`${BASE}/runs/${runId}/judgments/${encodeURIComponent(assetId)}`, {
		method: 'PATCH',
		body: JSON.stringify({ user_override: override })
	});
}

export async function commitRun(
	runId: number,
	albumName: string,
	description: string | null = null
): Promise<CommitResponse> {
	return jsonFetch(`${BASE}/runs/${runId}/commit`, {
		method: 'POST',
		body: JSON.stringify({ album_name: albumName, description })
	});
}

// Server-side thumbnail proxy URL. Use in <img src=...> bindings — the
// API key stays server-side; the browser only sees this path.
export function thumbnailUrl(
	assetId: string,
	size: 'thumbnail' | 'preview' = 'thumbnail'
): string {
	return `${BASE}/assets/${encodeURIComponent(assetId)}/thumbnail?size=${size}`;
}

/**
 * Subscribe to the run's SSE progress channel. Returns a cleanup
 * function that closes the EventSource — call it on Svelte component
 * teardown.
 *
 * The backend stream stays open across the whole pipeline; the browser
 * may auto-reconnect on transient network drops. The callback receives
 * each event as it arrives.
 */
export function streamRun(
	runId: number,
	onEvent: (event: ProgressEvent) => void,
	onError?: (event: Event) => void
): () => void {
	const source = new EventSource(`${BASE}/runs/${runId}/stream`);

	const handle = (type: ProgressEvent['type']) => (msg: MessageEvent) => {
		try {
			const parsed = JSON.parse(msg.data) as ProgressEvent;
			onEvent(parsed);
		} catch {
			// Malformed event payload — drop it silently rather than
			// breaking the whole stream. Real progress events come from
			// our own backend, so this is defensive only.
		}
	};

	const types: ProgressEvent['type'][] = [
		'stage1_started',
		'stage1_complete',
		'stage2_progress',
		'stage3_complete',
		'done',
		'failed'
	];
	for (const t of types) {
		source.addEventListener(t, handle(t));
	}
	if (onError) {
		source.addEventListener('error', onError);
	}

	return () => source.close();
}
