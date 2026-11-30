import { create } from "zustand";
import { persist } from "zustand/middleware";
import { apiFetch } from "@/api/client";
import type { TokenResponse, User } from "@/types/api";

interface AuthState {
  token: string | null;
  user: User | null;
  isReady: boolean;
  login: (username: string, password: string) => Promise<User>;
  switchDemoRole: (username: string, password: string) => Promise<User>;
  logout: () => void;
  refreshMe: () => Promise<void>;
  markReady: () => void;
}

export const useAuthStore = create<AuthState>()(
  persist(
    (set, get) => ({
      token: null,
      user: null,
      isReady: false,
      login: async (username, password) => {
        const result = await apiFetch<TokenResponse>("/api/auth/login", {
          method: "POST",
          body: JSON.stringify({ username, password }),
        });
        set({ token: result.access_token, user: result.user, isReady: true });
        return result.user;
      },
      switchDemoRole: async (username, password) => get().login(username, password),
      logout: () => set({ token: null, user: null, isReady: true }),
      refreshMe: async () => {
        if (!get().token) {
          set({ isReady: true });
          return;
        }
        try {
          const user = await apiFetch<User>("/api/auth/me");
          set({ user, isReady: true });
        } catch (error) {
          set({ token: null, user: null, isReady: true });
          throw error;
        }
      },
      markReady: () => set({ isReady: true }),
    }),
    {
      name: "finagent-v2-auth",
      partialize: ({ token, user }) => ({ token, user }),
    },
  ),
);
