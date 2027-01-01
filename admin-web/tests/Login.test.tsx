import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import * as authApi from "../src/api/auth";
import type { MeInfo } from "../src/api/types";
import { Login } from "../src/pages/Login";

vi.mock("../src/api/auth", () => ({
  login: vi.fn(),
  changePassword: vi.fn(),
  fetch2faQr: vi.fn(),
  bind2fa: vi.fn(),
  fetchMe: vi.fn(),
  logoutApi: vi.fn(),
}));

const loginMock = vi.mocked(authApi.login);
const changePwdMock = vi.mocked(authApi.changePassword);
const qrMock = vi.mocked(authApi.fetch2faQr);
const bindMock = vi.mocked(authApi.bind2fa);
const meMock = vi.mocked(authApi.fetchMe);

const ME: MeInfo = { user_id: 7, name: "管理员", phone_mac: "admin" };

async function fillCreds(user: ReturnType<typeof userEvent.setup>) {
  await user.type(screen.getByPlaceholderText("请输入登录名"), "admin");
  await user.type(screen.getByPlaceholderText("请输入密码"), "InitPassw0rd!");
  await user.click(screen.getByRole("button", { name: "登 录" }));
}

describe("Login 状态机", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("账号口令直接登录成功 → onLoggedIn(me)", async () => {
    const user = userEvent.setup();
    loginMock.mockResolvedValue({ access_token: "t", refresh_token: "r" });
    meMock.mockResolvedValue(ME);
    const onLoggedIn = vi.fn();

    render(<Login onLoggedIn={onLoggedIn} />);
    await fillCreds(user);

    await waitFor(() => expect(onLoggedIn).toHaveBeenCalledWith(ME));
    expect(loginMock).toHaveBeenCalledWith({ phone_mac: "admin", password: "InitPassw0rd!" });
  });

  it("首登强制改密：password_change_required → 改密 → 回登录页", async () => {
    const user = userEvent.setup();
    loginMock.mockResolvedValueOnce({ status: "password_change_required", challenge: "c-pwd" });
    changePwdMock.mockResolvedValue({});

    render(<Login onLoggedIn={vi.fn()} />);
    await fillCreds(user);

    expect(await screen.findByText(/首次登录需修改初始密码/)).toBeInTheDocument();
    await user.type(screen.getByPlaceholderText("至少 12 位"), "ChangedPassw0rd!");
    await user.click(screen.getByRole("button", { name: "确认修改" }));

    await waitFor(() => expect(changePwdMock).toHaveBeenCalledWith("c-pwd", "ChangedPassw0rd!"));
    expect(await screen.findByText("密码已修改，请用新密码登录")).toBeInTheDocument();
    expect(screen.getByPlaceholderText("请输入登录名")).toBeInTheDocument();
  });

  it("首次绑定 2FA：二维码+密钥 → 动态码绑定 → 展示一次性恢复码", async () => {
    const user = userEvent.setup();
    loginMock.mockResolvedValueOnce({
      status: "bind_totp_required",
      challenge: "c-bind",
      totp_secret: "JBSWY3DPEHPK3PXP",
    });
    qrMock.mockResolvedValue({ qr_data_uri: "data:image/png;base64,AAAA" });
    bindMock.mockResolvedValue({ recovery_codes: ["CODE-1", "CODE-2"] });

    render(<Login onLoggedIn={vi.fn()} />);
    await fillCreds(user);

    expect(await screen.findByText(/首次登录需绑定 2FA/)).toBeInTheDocument();
    await waitFor(() => expect(qrMock).toHaveBeenCalledWith("c-bind"));
    const img = await screen.findByAltText("2FA 绑定二维码");
    expect(img).toHaveAttribute("src", "data:image/png;base64,AAAA");
    expect(screen.getByLabelText("密钥（Base32）")).toHaveValue("JBSWY3DPEHPK3PXP");

    await user.type(screen.getByPlaceholderText("6 位动态码"), "123456");
    await user.click(screen.getByRole("button", { name: "确认绑定" }));

    await waitFor(() => expect(bindMock).toHaveBeenCalledWith("c-bind", "123456"));
    expect(await screen.findByText(/CODE-1/)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "我已保存，去登录" }));
    expect(screen.getByPlaceholderText("请输入登录名")).toBeInTheDocument();
  });

  it("2FA 登录：2fa_required → 提交动态码 → 登录成功", async () => {
    const user = userEvent.setup();
    loginMock.mockResolvedValueOnce({ status: "2fa_required", challenge: "c-2fa" });
    loginMock.mockResolvedValueOnce({ access_token: "t2", refresh_token: "r2" });
    meMock.mockResolvedValue(ME);
    const onLoggedIn = vi.fn();

    render(<Login onLoggedIn={onLoggedIn} />);
    await fillCreds(user);

    expect(await screen.findByText(/该账号已启用 2FA/)).toBeInTheDocument();
    await user.type(screen.getByPlaceholderText("6 位动态码"), "654321");
    await user.click(screen.getByRole("button", { name: "提交验证并登录" }));

    await waitFor(() =>
      expect(loginMock).toHaveBeenLastCalledWith({ challenge: "c-2fa", totp: "654321" }),
    );
    await waitFor(() => expect(onLoggedIn).toHaveBeenCalledWith(ME));
  });

  it("登录失败展示错误信息（不跳转）", async () => {
    const user = userEvent.setup();
    loginMock.mockRejectedValue(new Error("账号或密码错误"));
    const onLoggedIn = vi.fn();

    render(<Login onLoggedIn={onLoggedIn} />);
    await fillCreds(user);

    expect(await screen.findByText("账号或密码错误")).toBeInTheDocument();
    expect(onLoggedIn).not.toHaveBeenCalled();
  });
});
