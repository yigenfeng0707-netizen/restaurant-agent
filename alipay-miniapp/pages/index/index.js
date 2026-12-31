const app = getApp();

const NOTE_KEY = "tool_notes_v1";

Page({
  data: {
    today: "",
    weekday: "",
    notes: [],
    noteInput: "",
    statsText: "",
    charCount: 0,
    lineCount: 0,
  },

  onLoad() {
    const d = new Date();
    const weekdays = ["日", "一", "二", "三", "四", "五", "六"];
    this.setData({
      today: `${d.getFullYear()} 年 ${d.getMonth() + 1} 月 ${d.getDate()} 日`,
      weekday: "星期" + weekdays[d.getDay()],
      notes: this.loadNotes(),
    });
  },

  loadNotes() {
    const res = my.getStorageSync({ key: NOTE_KEY });
    return (res && res.data) || [];
  },

  saveNotes(notes) {
    my.setStorageSync({ key: NOTE_KEY, data: notes });
  },

  onNoteInput(e) {
    this.setData({ noteInput: (e.detail && e.detail.value) || "" });
  },

  addNote() {
    const text = (this.data.noteInput || "").trim();
    if (!text) {
      my.showToast({ content: "请输入内容", type: "fail", duration: 1500 });
      return;
    }
    const notes = [{ id: Date.now(), text: text, time: this.data.today }].concat(
      this.data.notes
    );
    this.saveNotes(notes);
    this.setData({ notes: notes, noteInput: "" });
    my.showToast({ content: "已保存", duration: 1200 });
  },

  removeNote(e) {
    const id = e.currentTarget.dataset.id;
    const notes = this.data.notes.filter((n) => n.id !== id);
    this.saveNotes(notes);
    this.setData({ notes: notes });
  },

  onStatsInput(e) {
    const text = (e.detail && e.detail.value) || "";
    const chars = text.replace(/\s/g, "").length;
    const lines = text ? text.split("\n").filter((l) => l.trim()).length : 0;
    this.setData({ statsText: text, charCount: chars, lineCount: lines });
  },

  clearStats() {
    this.setData({ statsText: "", charCount: 0, lineCount: 0 });
  },
});
