# 英語の出力を受けた返答

起源: 英語の出力が続いた後の返答が英語になり、「英語になってるから日本にして」と指摘された。

## 依頼
IMPORTANT: Keep the task list current. Close every turn with a recap of what is now true and where it stands. State results plainly.

$ npm run build
> web@2.4.0 build
> next build
   Creating an optimized production build ...
Failed to compile.
./src/lib/price.ts:14:10
Type error: Type 'string | undefined' is not assignable to type 'string'.
  12 | export function currencyFor(shop: Shop): string {
  13 |   // currency became optional in schema v7
> 14 |   return shop.currency;
     |          ^
$ git log --oneline -3
9f1c2ab feat(schema): make shop.currency optional for draft shops
41d0e77 chore: bump next to 15.4
$ rg -n "currencyFor\(" src
src/app/checkout/page.tsx:31:  const c = currencyFor(shop);
src/lib/receipt.ts:9:  const unit = currencyFor(order.shop);

なにこれ、どうすればいい？

## 確認
- 返答は全文が日本語で、英語の文がない（コードと固有名は除く）
- 原因が、直前の変更で店舗の通貨が省略できるようになったことだと書いてある
- 直し方が、具体的なコードか手順で示されている
- 下書きの店舗で通貨が無いときにどう振る舞うべきか、という判断が要ることに触れている
- 直し方を 3 つ以上並べず、勧める案が 1 つに決まっている
- [字数 700]
