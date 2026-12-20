import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import ShardShortNotice from '../components/ShardShortNotice.jsx';

describe('ShardShortNotice', () => {
  it('shows what was needed and what was there', () => {
    render(<ShardShortNotice report={{ shard_short: { shard: 0, need: 4, have: 1.5, count: 2 } }} />);
    expect(screen.getByTestId('shard-short')).toHaveTextContent('needed $4.00');
    expect(screen.getByTestId('shard-short')).toHaveTextContent('had $1.50');
  });

  it('shows nothing without a shortfall', () => {
    for (const report of [undefined, null, { place: 0 }]) {
      const { container, unmount } = render(<ShardShortNotice report={report} />);
      expect(container).toBeEmptyDOMElement();
      unmount();
    }
  });
});
