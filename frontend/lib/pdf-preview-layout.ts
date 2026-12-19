/** Bound one preview canvas even for unusually wide/tall PDF page boxes. */
export function pdfPreviewLayout(pageWidth: number, pageHeight: number, availableWidth: number, pixelRatio: number) {
  if (![pageWidth, pageHeight, availableWidth, pixelRatio].every((value) => Number.isFinite(value) && value > 0)) throw new Error("Invalid PDF page dimensions");
  const cssScale = Math.min(Math.max(1, availableWidth - 32) / pageWidth, 4096 / pageWidth, 4096 / pageHeight);
  const scale = Math.min(cssScale * Math.min(pixelRatio, 2), 4096 / pageWidth, 4096 / pageHeight, Math.sqrt(4_000_000 / (pageWidth * pageHeight)));
  return { scale, width: Math.max(1, Math.floor(pageWidth * scale)), height: Math.max(1, Math.floor(pageHeight * scale)), cssWidth: pageWidth * cssScale, cssHeight: pageHeight * cssScale };
}
