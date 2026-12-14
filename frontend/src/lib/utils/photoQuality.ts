// Pure photo-size logic for the "this photo may be unreadable" tip. No DOM -
// tested with the node test runner (npm test).

/** Below this many pixels on the longer side a page of handwriting is hard to
 *  read: laptop webcams give 1280x720, phones 3000+ px. */
export const LOW_RESOLUTION_LONG_SIDE = 1600;

export interface PhotoSize {
  width: number;
  height: number;
}

export function isLowResolution(size: PhotoSize): boolean {
  return Math.max(size.width, size.height) < LOW_RESOLUTION_LONG_SIDE;
}

/** "1280×720" */
export function formatPhotoSize(size: PhotoSize): string {
  return `${size.width}×${size.height}`;
}
