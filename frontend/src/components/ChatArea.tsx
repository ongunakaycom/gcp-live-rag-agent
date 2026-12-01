import React from 'react';

const ChatArea: React.FC = () => {
  return (
    <div className="flex-1 p-4 overflow-auto">
      <div className="bg-secondary-color p-4 rounded-lg">
        <p>Chat messages will appear here.</p>
      </div>
    </div>
  );
};

export default ChatArea;