import { client, unwrap } from "./client";
import type { LoginResult, MeInfo } from "./types";

export type LoginBody = Record<string, unknown> & {
  phone_mac?: string;
  password?: string;
  challenge?: string;
  totp?: string;
  recovery_code?: string;
};

export function login(body: LoginBody) {
  return unwrap<LoginResult>(client.POST("/api/v1/admin/auth/login", { body }));
}

export function changePassword(challenge: string, newPassword: string) {
  return unwrap<unknown>(
    client.POST("/api/v1/admin/auth/password/change", {
      body: { challenge, new_password: newPassword },
    }),
  );
}

export function fetch2faQr(challenge: string) {
  return unwrap<{ qr_data_uri: string }>(
    client.POST("/api/v1/admin/auth/2fa/qr", { body: { challenge } }),
  );
}

export function bind2fa(challenge: string, totp: string) {
  return unwrap<{ recovery_codes: string[] }>(
    client.POST("/api/v1/admin/auth/2fa/bind", { body: { challenge, totp } }),
  );
}

export function logoutApi() {
  return unwrap<{ status: string }>(client.POST("/api/v1/admin/auth/logout"));
}

export function fetchMe() {
  return unwrap<MeInfo>(client.GET("/api/v1/admin/auth/me"));
}
