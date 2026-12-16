/** Reuse the shipped GFM/math image parser without a browser or a second grammar. */
import { readFileSync } from 'node:fs';
import { getImageUrls, prepareImageRewrite, type UrlRewrite } from './imagePaths';
import { LIMITS } from './constants';

try {
  const request = JSON.parse(readFileSync(0, 'utf8')) as {
    markdown: string;
    references?: UrlRewrite[];
    positions?: number[];
  };
  if (typeof request.markdown !== 'string') throw new Error('缺少 Markdown 文稿');
  if (Buffer.byteLength(request.markdown, 'utf8') > LIMITS.textFileBytes)
    throw new Error('Markdown 超过文稿容量上限');
  const rewrite = prepareImageRewrite(request.markdown, request.references ?? []);
  process.stdout.write(
    JSON.stringify({
      urls: getImageUrls(request.markdown),
      markdown: rewrite.apply(),
      edits: rewrite.edits,
      positions: (request.positions ?? []).map(rewrite.mapOffset),
    }),
  );
} catch (error) {
  process.stderr.write(error instanceof Error ? error.message : String(error));
  process.exitCode = 1;
}
