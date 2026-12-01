import React from 'react';

const Header: React.FC = () => {
  return (
    <header className="bg-secondary-color p-4 sticky-bottom">
      <div className="container mx-auto">
        <h1 className="text-xl font-bold">GCP Live RAG Agent</h1>
      </div>
    </header>
  );
};

export default Header;