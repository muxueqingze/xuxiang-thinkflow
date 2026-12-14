// Capture the main process IPC payload without changing the system clipboard.
module.exports = async function captureClipboard(application) {
  await application.evaluate(({ clipboard }) => {
    const capture = text => { globalThis.copiedReply = text; };
    clipboard.writeText = capture;
    if (clipboard.writeText !== capture) throw new Error('Unable to isolate clipboard');
  });
  return () => application.evaluate(() => globalThis.copiedReply);
};
