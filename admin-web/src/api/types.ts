/** 领域类型（后端返回为 dict，此处按页面用到的字段收敛类型，spec 07 §5）。 */

export interface MeInfo {
  user_id: number;
  tenant_id?: number | null;
  name?: string | null;
  phone_mac?: string | null;
  role?: string | null;
}

export interface LoginTokens {
  access_token: string;
  refresh_token?: string;
  token_type?: string;
  expires_in?: number;
  refresh_expires_in?: number;
}

export type LoginChallengeStatus =
  | "password_change_required"
  | "bind_totp_required"
  | "2fa_required";

export interface LoginChallenge {
  status: LoginChallengeStatus;
  challenge: string;
  totp_secret?: string;
  provisioning_uri?: string;
}

export type LoginResult = LoginTokens | LoginChallenge;

export interface Tenant {
  id: number;
  name: string;
  plan: string;
  status: string;
  store_count: number;
  quota_tokens_month: number;
}

export interface Store {
  id: number;
  name: string;
  status: string;
}

export interface ListResp<T> {
  items: T[];
  total?: number;
}

export interface KbDoc {
  id: number;
  store_id: number;
  title: string;
  doc_type: string;
  status: string;
  current_version_id?: number | null;
  updated_at?: string;
}

export interface ScriptItem {
  id: number;
  scene: string;
  content: string;
  version_no: number;
}

export interface QuotaStore {
  store_id: number;
  used: number;
  limit: number;
  used_pct: number;
}

export interface QuotaResp {
  plan: string;
  quota_tokens: number;
  total_used: number;
  reset_at: string;
  stores: QuotaStore[];
}

export interface AuditItem {
  id: number;
  action: string;
  resource: string;
  actor_type: string;
  actor_id: number;
  created_at: string;
}

export interface GrayResp {
  store_ids: number[];
}

export interface LoginBehavior {
  window_days: number;
  summary: {
    logins: number;
    fails: number;
    locked: number;
    password_changes: number;
    totp_binds: number;
    logouts: number;
  };
  daily: { day: string; logins: number; fails: number }[];
  hourly: { hour: number; logins: number }[];
  accounts: { name: string; phone_mac: string; logins: number; fails: number; last_at?: string }[];
  ips: { ip: string; fails: number }[];
  recent: { at: string; action: string; actor: string; ip: string; reason: string }[];
}

export interface CustomerProfile {
  window_days: number;
  overview: { total: number; consented: number; new_customers: number; phone_consented: number };
  tags: { tag: string; cnt: number }[];
  frequency: { bucket: string; customers: number; avg_amount: number }[];
  channels: { platform: string; orders: number; amount: number }[];
  top_customers: {
    nickname: string;
    tags: string;
    orders: number;
    amount: number;
    last_order: string;
  }[];
}

export interface FeedbackGroupStat {
  key: string;
  total: number;
  up: number;
  down: number;
  satisfaction_rate: number | null;
}

export interface FeedbackHardCase {
  id: number;
  text: string;
  reply: string;
  intent: string;
  skill: string;
  reason: string;
  created_at?: string | null;
}

export interface FeedbackSummary {
  days: number;
  total: number;
  up: number;
  down: number;
  satisfaction_rate: number | null;
  by_skill: FeedbackGroupStat[];
  by_intent: FeedbackGroupStat[];
  hard_cases: FeedbackHardCase[];
}

export interface MemoryItem {
  id: number;
  scope: string;
  subject_key: string;
  memory_type: string;
  content: string;
  source: string;
  confidence: number | null;
  expires_at?: string | null;
  created_at?: string | null;
}

export interface HardCaseExport {
  days: number;
  count: number;
  yaml: string;
}

export interface AlertItem {
  id: number;
  tenant_id: number;
  store_id: number | null;
  alert_type: string;
  level: string;
  title: string;
  status: string;
  detail: string;
  source: string;
  dedup_key: string;
  count: number;
  first_fired_at?: string | null;
  last_fired_at?: string | null;
  acked_by?: number | null;
  acked_at?: string | null;
  resolved_at?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface AlertCounts {
  open: number;
  ack: number;
  resolved: number;
}

export interface AlertListResp {
  items: AlertItem[];
  counts: AlertCounts;
  total: number;
  offset?: number;
  limit?: number;
}

export interface AlertEvaluateResp {
  fired: string[];
  resolved: string[];
}

export interface AlertThresholds {
  satisfaction_min_samples: number;
  satisfaction_min_rate: number;
  guardrail_block_min_samples: number;
  guardrail_block_rate: number;
  queue_backlog_threshold: number;
}

export interface AlertChannels {
  wecom_enabled: boolean;
  feishu_enabled: boolean;
  webhook_enabled: boolean;
}

export interface AlertSettings {
  thresholds: AlertThresholds;
  channels: AlertChannels;
  mute_until?: string | null;
  mute_reason?: string;
  muted: boolean;
  updated_at?: string | null;
  updated_by?: number | null;
  defaults: { thresholds: AlertThresholds; channels: AlertChannels };
}

export interface AlertStatsDaily {
  date: string;
  day: string;
  fired: number;
  resolved: number;
}

export interface AlertStatsByType {
  alert_type: string;
  count: number;
  open: number;
  resolved: number;
}

export interface AlertStats {
  days: number;
  daily: AlertStatsDaily[];
  by_type: AlertStatsByType[];
  totals: { fired: number; resolved: number };
}

export interface ReviewInsightsOverview {
  total: number;
  bad: number;
  replied: number;
  ignored: number;
  pending: number;
  bad_replied: number;
  bad_reply_rate: number | null;
  reply_rate: number | null;
  avg_rating: number | null;
  avg_reply_hours: number | null;
}

export interface ReviewPlatformStat {
  platform: string;
  total: number;
  bad: number;
  replied: number;
  bad_replied: number;
  bad_reply_rate: number | null;
}

export interface ReviewDailyStat {
  date: string;
  day: string;
  total: number;
  bad: number;
  replied: number;
  bad_replied: number;
}

export interface ReviewBadItem {
  id: number;
  store_id: number;
  platform: string;
  rating: number;
  content: string;
  reply_status: string;
  reply_content?: string | null;
  synced_at?: string | null;
  replied_at?: string | null;
}

export interface ReviewInsights {
  days: number;
  store_id: number | null;
  overview: ReviewInsightsOverview;
  by_platform: ReviewPlatformStat[];
  daily: ReviewDailyStat[];
  recent_bad: ReviewBadItem[];
}
