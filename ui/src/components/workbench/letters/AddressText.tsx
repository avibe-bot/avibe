import { Fragment } from 'react';

/** An address too long for its line breaks before the @ or a dot. Its place needs `[overflow-wrap:anywhere]`, for a name that is too long by itself. */
export function AddressText({ value }: { value: string }) {
  return (
    <>
      {value.split(/(?=[@.])/).map((part, index) => (
        <Fragment key={index}>
          {index > 0 ? <wbr /> : null}
          {part}
        </Fragment>
      ))}
    </>
  );
}
