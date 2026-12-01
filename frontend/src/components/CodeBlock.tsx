import React from 'react';

interface CodeBlockProps {
  code: string;
}

const CodeBlock: React.FC<CodeBlockProps> = ({ code }) => {
  return (
    <div className="bg-secondary-color p-4 rounded-lg">
      <pre className="text-sm">
        <code>{code}</code>
      </pre>
    </div>
  );
};

export default CodeBlock;