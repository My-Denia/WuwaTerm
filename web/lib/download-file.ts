/** Hands a string to the browser as a file download. Nothing is stored or sent; the blob lives for one second. */
export function downloadFile(name: string, content: string, type = 'application/json') {
  const url = URL.createObjectURL(new Blob([content], { type }));
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  const link = document.createElement('a'); link.href = url; link.download = name; link.click();
}
