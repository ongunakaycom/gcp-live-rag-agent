import React from 'react';

interface SourceCardProps {
  title: string;
  content: string;
}

const SourceCard: React.FC<SourceCardProps> = ({ title, content }) => {
  return (
    <div className="bg-secondary-color p-4 rounded-lg mb-4">
      <h3 className="text-lg font-bold mb-2">{title}</h3>
      <p>{content}</p>
    </div>
  );
};

export default SourceCard;