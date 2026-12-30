import { writable } from 'svelte/store';
import { callGapOperation } from '$lib/gap-operations';
import { GapSdkError } from '$lib/gap-client';
import { logoutSession } from '$lib/api';

export const isAuthenticated = writable(false);
export const user = writable<{
    username: string;
    wallet_address?: string;
    role?: string;    // user | admin | superadmin
    plan?: string;    // free | pro | enterprise
} | null>(null);

/**
 * Decode a JWT payload (without verification — the server verifies).
 * Supports RFC 8037 base64url payloads for initial display before `Me` GraphQL resolves.
 */
function decodeJwtPayload(token: string): Record<string, any> | null {
    try {
        const parts = token.split('.');
        if (parts.length !== 3) return null;
        const b64 = parts[1].replace(/-/g, '+').replace(/_/g, '/');
        const padLen = (4 - (b64.length % 4)) % 4;
        const payload = JSON.parse(atob(b64 + '='.repeat(padLen)));
        return payload;
    } catch {
        return null;
    }
}

/** Shorten a wallet address for display: 3ryq...eu3G */
export function shortWallet(addr: string | undefined | null): string {
    if (!addr) return 'User';
    if (addr.length <= 10) return addr;
    return `${addr.slice(0, 4)}...${addr.slice(-4)}`;
}

// Initialize from localStorage if running in browser
if (typeof window !== 'undefined') {
    const token = localStorage.getItem('access_token');
    if (token) {
        // Immediately set auth state with cached username (or JWT subject)
        const payload = decodeJwtPayload(token);
        const username =
            localStorage.getItem('cached_username') ||
            payload?.username ||
            payload?.sub ||
            'User';
        isAuthenticated.set(true);
        user.set({ username });

        // Validate token & hydrate latest user profile via GraphQL `query Me`
        callGapOperation<Record<string, any> | null>('Me', 'me', undefined, {
            allowNull: true,
            skipAuthRedirect: true
        })
            .then((data) => {
                if (data) {
                    localStorage.setItem('cached_username', data.username);
                    user.set({
                        username: data.username,
                        wallet_address: data.wallet_address,
                        role: data.role,
                        plan: data.plan,
                    });
                } else {
                    localStorage.removeItem('access_token');
                    localStorage.removeItem('cached_username');
                    isAuthenticated.set(false);
                    user.set(null);
                }
            })
            .catch((err: unknown) => {
                // Only clear token on definitive auth failures; keep cached session if offline
                if (err instanceof GapSdkError && (err.status === 401 || err.status === 403)) {
                    localStorage.removeItem('access_token');
                    localStorage.removeItem('cached_username');
                    isAuthenticated.set(false);
                    user.set(null);
                }
            });
    }
}

export async function logout() {
    if (typeof window !== 'undefined') {
        const token = localStorage.getItem('access_token');
        if (token) {
            await logoutSession();
        }
        localStorage.removeItem('access_token');
        localStorage.removeItem('cached_username');
    }
    isAuthenticated.set(false);
    user.set(null);
    window.location.reload();
}
