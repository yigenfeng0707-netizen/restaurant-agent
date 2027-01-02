const { api } = require("../../utils/api");

Page({
  data: {
    storeName: "示例门店",
    text: "",
    log: [],
    sending: false,
  },

  onShow() {
    this.setData({ storeName: getApp().globalData.storeName });
  },

  onInput(e) {
    this.setData({ text: e.detail.value });
  },

  nextId() {
    const log = this.data.log;
    return log.length ? log[log.length - 1].id + 1 : 1;
  },

  send() {
    const text = (this.data.text || "").trim();
    if (!text || this.data.sending) return;
    const storeId = getApp().globalData.storeId;
    const log = this.data.log.concat([{ id: this.nextId(), role: "user", text: text }]);
    this.setData({ text: "", log: log, sending: true });
    api
      .assistantChat(storeId, text)
      .then((r) => {
        const next = this.data.log.concat([
          {
            id: this.nextId(),
            role: "assistant",
            text: r.reply || "（无回复）",
            userText: text,
            intent: r.intent || "",
            skill: r.skill || "",
            tools: r.tools || [],
            rating: 0,
          },
        ]);
        this.setData({ log: next });
        if (r.proposal_ids && r.proposal_ids.length) {
          wx.showToast({ title: "已生成提案 #" + r.proposal_ids.join(","), icon: "none" });
        }
      })
      .catch((err) => {
        const next = this.data.log.concat([
          { id: this.nextId(), role: "assistant", text: "请求失败：" + err.message, rating: 0 },
        ]);
        this.setData({ log: next });
      })
      .then(() => this.setData({ sending: false }));
  },

  rate(e) {
    const idx = Number(e.currentTarget.dataset.idx);
    const rating = Number(e.currentTarget.dataset.rating);
    const item = this.data.log[idx];
    if (!item || item.role !== "assistant" || item.rating) return;
    const storeId = getApp().globalData.storeId;
    api
      .assistantFeedback({
        store_id: storeId,
        rating: rating,
        user_text: item.userText || "",
        reply_text: item.text || "",
        intent: item.intent || "",
        skill: item.skill || "",
        tool_names: item.tools || [],
      })
      .then(() => {
        const log = this.data.log.slice();
        log[idx] = Object.assign({}, log[idx], { rating: rating });
        this.setData({ log: log });
        wx.showToast({ title: "感谢反馈", icon: "none" });
      })
      .catch((err) => wx.showToast({ title: "反馈失败：" + err.message, icon: "none" }));
  },
});
